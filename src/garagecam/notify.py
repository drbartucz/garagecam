"""Twilio texts (SMS/MMS) and voice calls, plus signed picture links for MMS.

Twilio fetches MMS pictures from a public URL. Pictures are served by this app at
/m/... through the Cloudflare Tunnel; that path skips the Cloudflare Access login
and is instead protected by an HMAC signature that expires.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from pathlib import Path
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape

log = logging.getLogger(__name__)

TWILIO_TIMEOUT_SEC = 30


# --------------------------------------------------------------------------- signed links


def sign_media(secret: str, rel_path: str, expires: int) -> str:
    msg = f"{rel_path}:{expires}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def verify_media(secret: str, rel_path: str, expires: str, sig: str, now: float | None = None) -> bool:
    if not secret:
        return False
    try:
        exp = int(expires)
    except (TypeError, ValueError):
        return False
    if (now if now is not None else time.time()) > exp:
        return False
    return hmac.compare_digest(sign_media(secret, rel_path, exp), sig or "")


def media_url(base_url: str, secret: str, rel_path: str, hours: float, now: float | None = None) -> str:
    exp = int((now if now is not None else time.time()) + hours * 3600)
    sig = sign_media(secret, rel_path, exp)
    return f"{base_url}/m/{quote(rel_path)}?{urlencode({'e': exp, 's': sig})}"


# --------------------------------------------------------------------------- Twilio


def call_twiml(message: str, ack_url: str) -> str:
    """TwiML that reads the warning and waits for 1 to acknowledge."""
    say = escape(message + " Press 1 to acknowledge and silence the alarm.")
    return (
        "<Response>"
        f'<Gather numDigits="1" timeout="8" method="POST" action="{escape(ack_url)}">'
        f'<Say loop="3">{say}</Say>'
        "</Gather>"
        "<Say>No response. You will be called again.</Say>"
        "</Response>"
    )


class Notifier:
    def __init__(self, cfg, data_dir: Path):
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self._client = None
        self.on_result = None  # called with (sent, tried, last error) after each text
        if not cfg.dry_run:
            from twilio.http.http_client import TwilioHttpClient
            from twilio.rest import Client

            # A timeout so a dead internet link can't hang a text or call forever.
            self._client = Client(cfg.twilio_account_sid, cfg.twilio_auth_token,
                                  http_client=TwilioHttpClient(timeout=TWILIO_TIMEOUT_SEC))

    # Public link for a file under data_dir, or None if links are not configured.
    def link_for(self, path: Path | None) -> str | None:
        if not path or not self.cfg.public_base_url or not self.cfg.media_signing_secret:
            return None
        rel = Path(path).resolve().relative_to(self.data_dir.resolve()).as_posix()
        return media_url(self.cfg.public_base_url, self.cfg.media_signing_secret, rel,
                         self.cfg.media_link_hours)

    def text(self, body: str, picture: Path | None = None, numbers: list[str] | None = None,
             accepted: list[str] | None = None) -> int:
        """Send to every alert number (or just numbers). Returns how many Twilio
        accepted (queued); that is not yet delivered. If accepted is a list, the
        numbers Twilio accepted are appended to it."""
        numbers = numbers if numbers is not None else self.cfg.alert_numbers
        link = self.link_for(picture)
        ok = 0
        last_err = None
        for number in numbers:
            if self._client is None:
                log.info("DRY RUN text to %s: %s%s", number, body, f" [picture {link or picture}]" if picture else "")
                ok += 1
                if accepted is not None:
                    accepted.append(number)
                continue
            try:
                kwargs = {"to": number, "from_": self.cfg.twilio_from_number, "body": body}
                if link:
                    kwargs["media_url"] = [link]
                msg = self._client.messages.create(**kwargs)
                log.info("Text to %s queued: %s", number, msg.sid)
                ok += 1
                if accepted is not None:
                    accepted.append(number)
            except Exception as err:  # keep going so other numbers still get it
                log.exception("Text to %s failed", number)
                last_err = err
        if self.on_result:
            self.on_result(ok, len(numbers), last_err)
        return ok

    def call(self, number: str, message: str, alarm_id: str) -> str | None:
        ack_url = f"{self.cfg.public_base_url}/twilio/ack?{urlencode({'alarm': alarm_id})}"
        twiml = call_twiml(message, ack_url)
        if self._client is None:
            log.info("DRY RUN call to %s: %s", number, message)
            return "DRYRUN"
        try:
            call = self._client.calls.create(to=number, from_=self.cfg.twilio_from_number,
                                             twiml=twiml, timeout=30)
            log.info("Call to %s placed: %s", number, call.sid)
            return call.sid
        except Exception:
            log.exception("Call to %s failed", number)
            return None

    def validate_twilio_request(self, url: str, params: dict, signature: str) -> bool:
        if self.cfg.dry_run and self.cfg.simulate:
            return True
        from twilio.request_validator import RequestValidator

        return RequestValidator(self.cfg.twilio_auth_token).validate(url, params, signature)

"""Email backup for alerts, over SMTP.

Every text the garage cam sends is also emailed (John's choice, 2026-12-13; the
daily check only when its text isn't accepted), so a
Twilio outage or a dropped text still leaves a copy in the inbox. The picture is
attached when it is small enough, and any links (picture, clip, live view) go in
the body. Credentials live only in .env.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

log = logging.getLogger(__name__)

SMTP_TIMEOUT_SEC = 30
SUBJECT_MAX = 70


def subject_for(body: str) -> str:
    """A short subject from the first sentence of the text."""
    first = body.strip().split(". ")[0].strip().rstrip(".")
    if not first.lower().startswith("garage"):
        first = "Garage cam: " + first
    return first if len(first) <= SUBJECT_MAX else first[: SUBJECT_MAX - 3].rstrip() + "..."


def build_message(sender: str, recipients: list[str], body: str, picture: Path | None = None,
                  links: list[tuple[str, str]] | None = None, max_attach_bytes: int = 0) -> EmailMessage:
    """links is a list of (label, url). The picture is attached if it exists and is
    at most max_attach_bytes (0 = never attach)."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject_for(body)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1] if "@" in sender else None)
    lines = [body.strip(), ""]
    attached = False
    if picture is not None:
        p = Path(picture)
        try:
            size = p.stat().st_size
        except OSError:
            size = None
        if size is not None and 0 < size <= max_attach_bytes:
            attached = True
        elif size is not None and size > max_attach_bytes and max_attach_bytes:
            lines.append(f"(Picture not attached: {size / 1e6:.1f} MB is over the limit.)")
    for label, url in links or []:
        if url:
            lines.append(f"{label}: {url}")
    lines += ["", "Replies to this email aren't read. To sound or stop the siren or acknowledge "
              "an alarm, reply to the text message or use the live view page."]
    msg.set_content("\n".join(lines).rstrip() + "\n")
    if attached:
        p = Path(picture)
        subtype = "png" if p.suffix.lower() == ".png" else "jpeg"
        msg.add_attachment(p.read_bytes(), maintype="image", subtype=subtype, filename=p.name)
    return msg


class Mailer:
    def __init__(self, cfg):
        self.cfg = cfg
        self.on_result = None  # called with (ok, last error) after each email

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.smtp_host and self.cfg.alert_emails)

    def send(self, body: str, picture: Path | None = None,
             links: list[tuple[str, str]] | None = None, to: list[str] | None = None) -> bool:
        """Email every alert address (or just to). Returns True if the server took it."""
        if not self.enabled:
            return False
        to = to if to is not None else self.cfg.alert_emails
        if not to:
            return False
        msg = build_message(self.cfg.email_from or self.cfg.smtp_user, to, body, picture, links,
                            int(self.cfg.email_max_attach_mb * 1_000_000))
        if self.cfg.dry_run:
            log.info("DRY RUN email to %s: %s%s", ", ".join(to), msg["Subject"],
                     " [picture attached]" if msg.is_multipart() else "")
            self._report(True, None)
            return True
        try:
            self._deliver(msg)
            log.info("Email to %s sent: %s", ", ".join(to), msg["Subject"])
            self._report(True, None)
            return True
        except Exception as err:
            log.exception("Email to %s failed", ", ".join(to))
            self._report(False, err)
            return False

    def login_check(self) -> None:
        """Connect and sign in without sending anything (for --check-config)."""
        with self._connect() as server:
            server.noop()

    def _deliver(self, msg: EmailMessage) -> None:
        with self._connect() as server:
            server.send_message(msg)

    def _connect(self) -> smtplib.SMTP:
        c = self.cfg
        ctx = ssl.create_default_context()
        if c.smtp_security == "ssl":
            server = smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, timeout=SMTP_TIMEOUT_SEC, context=ctx)
        else:
            server = smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=SMTP_TIMEOUT_SEC)
        try:
            if c.smtp_security == "starttls":
                server.starttls(context=ctx)
            if c.smtp_user:
                server.login(c.smtp_user, c.smtp_password)
        except Exception:
            server.close()
            raise
        return server

    def _report(self, ok: bool, err) -> None:
        if self.on_result:
            try:
                self.on_result(ok, err)
            except Exception:
                log.exception("Email result handler failed")

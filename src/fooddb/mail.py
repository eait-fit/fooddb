"""Outgoing mail, a port with two backends. `resend` posts to the Resend API. `log` writes the message to the server
log, for development, and only when FOODDB__BACKEND__MAIL=log is set explicitly: a sign-in link in a log is a sign-in."""

import logging
import os

import httpx

log = logging.getLogger(__name__)


def backend() -> str | None:
    return os.environ.get("FOODDB__BACKEND__MAIL") or ("resend" if os.environ.get("FOODDB__BACKEND__RESEND_API_KEY") else None)


def configured() -> bool:
    return backend() in ("resend", "log")


def surely_not_sent(e: Exception) -> bool:
    """False when only the answer was lost, a timeout for one: the provider may have taken the mail."""
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code not in (502, 504)
    return isinstance(e, (RuntimeError, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.LocalProtocolError))


def send(to: str, subject: str, body: str, html: str | None = None) -> None:
    """`body` is plain text and complete on its own; `html` is the same message for a client that shows it."""
    match backend():
        case "log":
            log.info("mail to %s: %s\n%s", to, subject, body)
        case "resend":
            key = os.environ.get("FOODDB__BACKEND__RESEND_API_KEY", "").strip()
            sender = os.environ.get("FOODDB__BACKEND__MAIL_FROM")
            if not key or not sender:
                raise RuntimeError("set FOODDB__BACKEND__RESEND_API_KEY and FOODDB__BACKEND__MAIL_FROM")
            if not (key.isascii() and key.isprintable()):
                raise RuntimeError("FOODDB__BACKEND__RESEND_API_KEY holds a character no key has")
            httpx.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {key}"}, timeout=15,
                       json={"from": sender, "to": [to], "subject": subject, "text": body} | ({"html": html} if html else {})).raise_for_status()
        case _:
            raise RuntimeError("no mail backend: set FOODDB__BACKEND__RESEND_API_KEY (or FOODDB__BACKEND__MAIL=log for development)")

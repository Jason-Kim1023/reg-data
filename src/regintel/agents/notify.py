"""Completion sinks. Log, file, webhook, or email. Not a chat.

The worker writes the completion row either way. A sink failure is the
caller's to audit. Nothing here posts to an assistant or a desktop.
"""

from __future__ import annotations

import json
import smtplib
from email.message import EmailMessage
from pathlib import Path

from regintel.config import Settings


def deliver_notice(settings: Settings, notice: dict, *, post=None, send_email=None) -> str:
    sink = settings.notify_sink
    if sink == "log":
        print(json.dumps(notice, default=str), flush=True)
        return "log"
    if sink == "file":
        if not settings.notify_file:
            raise RuntimeError("file sink needs REGINTEL_NOTIFY_FILE")
        path = Path(settings.notify_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(notice, default=str) + "\n")
        return "file"
    if sink == "webhook":
        if not settings.notify_url:
            raise RuntimeError("webhook sink needs REGINTEL_NOTIFY_URL")
        sender = post or _post
        sender(settings.notify_url, notice)
        return "webhook"
    if sink == "email":
        if not settings.notify_email or not settings.smtp_host:
            raise RuntimeError("email sink needs REGINTEL_NOTIFY_EMAIL and REGINTEL_SMTP_HOST")
        sender = send_email or _send_email
        sender(settings, notice)
        return "email"
    raise ValueError(f"unknown notify sink {sink}")


def _post(url: str, notice: dict) -> None:
    import httpx

    httpx.post(url, json=notice, timeout=10)


def _send_email(settings: Settings, notice: dict) -> None:
    message = EmailMessage()
    message["To"] = settings.notify_email
    message["From"] = settings.smtp_from or "regintel@localhost"
    message["Subject"] = f"regintel onboard {notice.get('scope_key') or ''}".strip()
    message.set_content(json.dumps(notice, indent=2, default=str))
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
        smtp.send_message(message)

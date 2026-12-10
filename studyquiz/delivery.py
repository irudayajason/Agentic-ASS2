import imaplib
import json
import logging
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate
from urllib.parse import quote

import httpx

from . import storage
from .render import render

logger = logging.getLogger(__name__)


def message_for(row):
    job_id = row["id"]
    result = json.loads(row["result"])
    recipient = os.environ["MAIL_TO"]
    sender = os.environ["MAIL_FROM"]
    domain = sender.rsplit("@", 1)[1]
    message = EmailMessage()
    message["Subject"] = f"StudyQuiz {job_id}"
    message["From"] = sender
    message["To"] = recipient
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = f"<studyquiz.{job_id}@{domain}>"
    message["X-StudyQuiz-Draft"] = row["draft_digest"]
    message.set_content(render(result))
    return message


def submit(message):
    host = os.environ["SMTP_HOST"]
    mode = os.getenv("SMTP_SECURITY", "plain")
    if mode not in {"plain", "starttls", "tls"}:
        raise ValueError("Invalid SMTP_SECURITY.")
    user = os.getenv("SMTP_USER")
    if user and mode == "plain":
        raise ValueError("SMTP login requires TLS.")
    context = ssl.create_default_context()
    port = int(os.getenv("SMTP_PORT", "1025"))
    connection = (smtplib.SMTP_SSL(host, port, timeout=12, context=context)
                  if mode == "tls" else smtplib.SMTP(host, port, timeout=12))
    with connection as server:
        if mode == "starttls":
            server.starttls(context=context)
        if user:
            server.login(user, os.environ["SMTP_PASSWORD"])
        server.send_message(message)


def matches(raw, expected):
    actual = BytesParser(policy=policy.default).parsebytes(raw)
    plain = actual.get_body(preferencelist=("plain",))
    recipients = {address.addr_spec.casefold() for address in getattr(actual["To"], "addresses", ())}
    return (
        actual["Message-ID"] == expected["Message-ID"]
        and actual["Subject"] == expected["Subject"]
        and str(expected["To"]).casefold() in recipients
        and plain is not None
        and plain.get_content().replace("\r\n", "\n") == expected.get_content()
    )


def mailpit_receipt(expected):
    base = os.environ["MAILPIT_URL"].rstrip("/")
    auth = (os.environ["MAILPIT_USER"], os.environ["MAILPIT_PASSWORD"]) if os.getenv("MAILPIT_USER") else None
    with httpx.Client(base_url=base, timeout=8, auth=auth) as client:
        result = client.get("/api/v1/search", params={"query": str(expected["Subject"]).split()[-1]})
        result.raise_for_status()
        for message in result.json().get("messages", []):
            message_id = quote(message["ID"], safe="")
            raw = client.get(f"/api/v1/message/{message_id}/raw")
            raw.raise_for_status()
            if matches(raw.content, expected):
                return {"provider": "mailpit", "inbox_id": message["ID"],
                        "received_at": message.get("Created")}
    return None


def imap_receipt(expected):
    with imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], int(os.getenv("IMAP_PORT", "993")),
                         ssl_context=ssl.create_default_context(), timeout=12) as client:
        client.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
        mailbox = os.getenv("IMAP_MAILBOX", "INBOX")
        code, _ = client.select(mailbox, readonly=True)
        if code != "OK":
            raise RuntimeError("IMAP mailbox selection failed.")
        code, result = client.uid("SEARCH", None, "HEADER", "Message-ID", f'"{expected["Message-ID"]}"')
        if code != "OK":
            raise RuntimeError("IMAP receipt lookup failed.")
        for uid in result[0].split():
            code, records = client.uid("FETCH", uid, "(BODY.PEEK[])")
            if code == "OK" and any(isinstance(record, tuple) and matches(record[1], expected) for record in records):
                return {"provider": "imap", "mailbox": mailbox, "inbox_id": uid.decode()}
    return None


def check_pending():
    provider = os.getenv("RECEIPT_PROVIDER", "mailpit")
    verifier = {"mailpit": mailpit_receipt, "imap": imap_receipt}[provider]
    current = []
    for row in storage.pending_deliveries():
        job_id, state = row["id"], row["delivery_status"]
        try:
            message = message_for(row)
            if state == "queued":
                if not storage.transition_delivery(job_id, "queued", "submitting"):
                    continue
                try:
                    submit(message)
                except Exception:
                    logger.exception("SMTP submission outcome uncertain for %s", job_id)
                    state = "uncertain"
                else:
                    state = "awaiting_receipt"
                storage.transition_delivery(job_id, "submitting", state)
            receipt = verifier(message)
            if receipt:
                storage.transition_delivery(job_id, state, "verified", {
                    **receipt, "verified_at": storage.now(), "message_id": str(message["Message-ID"]),
                    "recipient": str(message["To"]), "draft_digest": row["draft_digest"],
                })
            elif row["delivery_started_at"]:
                elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(row["delivery_started_at"])
                if elapsed > timedelta(minutes=15):
                    storage.transition_delivery(job_id, state, "needs_delivery_review")
        except Exception:
            logger.exception("Could not verify inbox receipt for %s", job_id)
            if row["delivery_started_at"]:
                elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(row["delivery_started_at"])
                if elapsed > timedelta(minutes=15):
                    storage.transition_delivery(job_id, state, "needs_delivery_review")
        current.append({"id": job_id, "delivery_status": storage.read(job_id)["delivery_status"]})
    return current

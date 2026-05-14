"""
poller.py — multi-mailbox IMAP poller daemon.

Replaces shxntanu's original Streamlit one-mailbox loop. For each
configured mailbox: connect, fetch UNSEEN messages from INBOX,
classify, move, log the decision, log into IMAP again next cycle.

Mailbox config comes from one env var:

    MAILBOXES=dave@9o4t.com|outlook|imap.gmail.com|993|<app-password>,
              quotes@9o4t.com|outlook|imap.gmail.com|993|<app-password>

Each row is `email|profile|server|port|password`. The `profile` is just
a hint that gets used as the hierarchy-file fallback when a
mailbox-specific file doesn't exist — letting you point e.g. all
"quotes" mailboxes at the same taxonomy.

This module can run standalone (`python -m src.poller`) inside Docker
on Railway, or be imported and started in-process by a wrapper.
"""

from __future__ import annotations

import email as email_lib
import imaplib
import logging
import os
import signal
import time
from dataclasses import dataclass

from dotenv import load_dotenv

from classifier import LLMConfig, classify, sanitize_mailbox
from lib.imap_apply import IMAPCreds, connect, move_message
from lib.info import get_email_body
from lib.storage import Store

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("poller")


# --- Mailbox config ---------------------------------------------------------

@dataclass
class MailboxSpec:
    email: str
    profile: str       # currently unused for routing — informational
    server: str
    port: int
    password: str


def parse_mailboxes(raw: str) -> list[MailboxSpec]:
    out: list[MailboxSpec] = []
    for row in raw.split(","):
        row = row.strip()
        if not row:
            continue
        parts = row.split("|")
        if len(parts) < 5:
            log.warning("skipping malformed mailbox row (need 5 pipe-fields): %r", row)
            continue
        out.append(MailboxSpec(
            email=parts[0].strip(),
            profile=parts[1].strip(),
            server=parts[2].strip(),
            port=int(parts[3].strip()),
            password=parts[4].strip(),
        ))
    return out


# --- The polling loop -------------------------------------------------------

_STOP = False


def _on_signal(_sig, _frame):
    global _STOP
    _STOP = True
    log.info("shutdown signal received")


def poll_once(mb: MailboxSpec, store: Store, cfg: LLMConfig) -> int:
    """Process all UNSEEN messages from this mailbox's INBOX exactly once.
    Returns the count of messages classified."""
    creds = IMAPCreds(
        server=mb.server, port=mb.port,
        username=mb.email, password=mb.password,
    )
    try:
        conn = connect(creds)
    except Exception as e:
        log.error("[%s] connect failed: %s", mb.email, e)
        return 0

    processed = 0
    try:
        typ, _ = conn.select("INBOX")
        if typ != "OK":
            log.error("[%s] cannot select INBOX", mb.email)
            return 0

        typ, data = conn.uid("SEARCH", None, "UNSEEN")
        if typ != "OK":
            log.error("[%s] UID SEARCH failed", mb.email)
            return 0
        uids = data[0].split()
        if not uids:
            return 0

        log.info("[%s] %d new message(s)", mb.email, len(uids))
        for raw_uid in uids:
            uid = raw_uid.decode() if isinstance(raw_uid, bytes) else raw_uid
            try:
                _process_one(conn, mb, uid, store, cfg)
                processed += 1
            except Exception as e:
                log.exception("[%s/%s] process failed: %s", mb.email, uid, e)
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return processed


def _process_one(
    conn: imaplib.IMAP4,
    mb: MailboxSpec,
    uid: str,
    store: Store,
    cfg: LLMConfig,
) -> None:
    # FETCH full message.
    typ, data = conn.uid("FETCH", uid, "(RFC822)")
    if typ != "OK" or not data or data[0] is None:
        log.warning("[%s/%s] FETCH returned %s", mb.email, uid, typ)
        return
    raw_bytes = data[0][1]
    msg = email_lib.message_from_bytes(raw_bytes)

    sender = msg.get("From", "")
    subject = msg.get("Subject", "")
    message_id = msg.get("Message-ID", "")
    body = get_email_body(msg)

    verdict = classify(
        mailbox=mb.email,
        sender=sender,
        subject=subject,
        body=body or "",
        cfg=cfg,
    )

    # Apply: move to the verdict folder. (Even if already correct, move_message
    # is a no-op when source == dest.)
    src = "INBOX"
    result = move_message(conn, src, uid, verdict.folder)

    dec_id = store.insert_decision(
        mailbox=mb.email,
        uid=uid,
        message_id=message_id,
        sender=sender,
        subject=subject,
        body_preview=(body or "")[:500],
        src_folder=src,
        verdict_folder=verdict.folder,
        retrieved=verdict.retrieved,
        llm_raw=verdict.raw,
        moved=result.moved,
        move_error=result.error,
    )
    log.info(
        "[%s/%s] -> %s%s (decision=%s, retrieved=%s)",
        mb.email, uid, verdict.folder,
        " (no-op already there)" if not result.moved and not result.error else
        (f" ERROR: {result.error}" if result.error else ""),
        dec_id[:8], ",".join(verdict.retrieved or []),
    )


def run(mailboxes: list[MailboxSpec], interval_sec: int, store: Store, cfg: LLMConfig) -> None:
    log.info(
        "starting poller (mailboxes=%d, interval=%ds, llm=%s @ %s)",
        len(mailboxes), interval_sec, cfg.model, cfg.base_url,
    )
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    while not _STOP:
        cycle_start = time.time()
        for mb in mailboxes:
            if _STOP:
                break
            try:
                poll_once(mb, store, cfg)
            except Exception as e:
                log.exception("[%s] poll cycle failed: %s", mb.email, e)
        # Sleep with quick wakeup on SIGTERM so the container exits fast.
        elapsed = time.time() - cycle_start
        wait = max(1.0, interval_sec - elapsed)
        deadline = time.time() + wait
        while not _STOP and time.time() < deadline:
            time.sleep(min(1.0, deadline - time.time()))
    log.info("poller exiting cleanly")


# --- Entrypoint --------------------------------------------------------------

def main() -> None:
    raw_mailboxes = os.getenv("MAILBOXES", "").strip()
    if not raw_mailboxes:
        log.error("MAILBOXES env var is empty; nothing to poll")
        raise SystemExit(1)
    mailboxes = parse_mailboxes(raw_mailboxes)
    if not mailboxes:
        log.error("no usable mailboxes after parsing MAILBOXES")
        raise SystemExit(1)
    interval = int(os.getenv("POLL_INTERVAL_SEC", "30"))
    cfg = LLMConfig.from_env()
    store = Store()
    log.info("loaded %d mailbox(es): %s", len(mailboxes),
             ", ".join(sanitize_mailbox(m.email) for m in mailboxes))
    run(mailboxes, interval, store, cfg)


if __name__ == "__main__":
    main()

"""
imap_apply.py — apply a folder verdict by moving a message via IMAP.

Replaces the SMTP-forward step in shxntanu's original architecture. Same
shape: "we got a verdict, now act on it." For us, acting = IMAP MOVE to
the resolved folder (creating it if missing).

Works against any IMAP4 server, including Microsoft 365 (with an app
password) and Gmail. Folder names are passed through verbatim — the
hierarchy JSON dictates the exact folder name, so the JSON IS the
contract between the classifier and the user's inbox.

A note on MOVE vs COPY+EXPUNGE: RFC 6851 (the MOVE extension) is supported
by both Microsoft 365 and Gmail. We probe for it on connect and fall back
to COPY + STORE +FLAGS \\Deleted + EXPUNGE when it's not present.
"""

from __future__ import annotations

import imaplib
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass
class IMAPCreds:
    server: str
    port: int
    username: str
    password: str
    use_ssl: bool = True


# --- Connection -------------------------------------------------------------

def connect(creds: IMAPCreds) -> imaplib.IMAP4:
    """Open an authenticated IMAP4 connection. Caller is responsible for
    calling .logout() when done."""
    if creds.use_ssl:
        c = imaplib.IMAP4_SSL(creds.server, creds.port)
    else:
        c = imaplib.IMAP4(creds.server, creds.port)
    c.login(creds.username, creds.password)
    return c


def supports_move(conn: imaplib.IMAP4) -> bool:
    typ, data = conn.capability()
    if typ != "OK":
        return False
    caps = b" ".join(data).upper()
    return b"MOVE" in caps


# --- Folder management ------------------------------------------------------

def ensure_folder(conn: imaplib.IMAP4, folder: str) -> str:
    """Create the folder if it doesn't exist. Returns the folder name
    actually used (some servers normalize hierarchical names)."""
    typ, _ = conn.select(_encode_mailbox(folder), readonly=True)
    if typ == "OK":
        conn.close()
        return folder
    # CREATE; if it already exists IMAP returns NO with "ALREADYEXISTS" —
    # which is harmless. We don't bother distinguishing.
    typ, resp = conn.create(_encode_mailbox(folder))
    if typ != "OK":
        log.warning("imap CREATE %s -> %s %r", folder, typ, resp)
    # SUBSCRIBE so Outlook / Gmail UIs see it.
    conn.subscribe(_encode_mailbox(folder))
    return folder


def _encode_mailbox(name: str) -> str:
    """IMAP mailbox names go on the wire as modified UTF-7 in the spec,
    but the imaplib stdlib accepts plain str/bytes for the common path.
    For our needs (ASCII folder names with hyphens and digits) this is
    safe. If a user adds non-ASCII folder names we'd need imaputf7."""
    if " " in name or '"' in name:
        return f'"{name}"'
    return name


# --- The move operation -----------------------------------------------------

@dataclass
class MoveResult:
    moved: bool
    new_uid: str | None
    error: str | None = None


def move_message(
    conn: imaplib.IMAP4,
    source_folder: str,
    uid: str,
    dest_folder: str,
) -> MoveResult:
    """Move message identified by UID from source to dest. Creates dest if
    missing. Idempotent — if the message is already in dest, no-op.
    """
    if source_folder == dest_folder:
        return MoveResult(moved=False, new_uid=uid)

    # SELECT source.
    typ, _ = conn.select(_encode_mailbox(source_folder))
    if typ != "OK":
        return MoveResult(moved=False, new_uid=None, error=f"select source {source_folder} failed")

    ensure_folder(conn, dest_folder)
    # Need to re-select source because ensure_folder selects readonly + closes.
    conn.select(_encode_mailbox(source_folder))

    if supports_move(conn):
        typ, resp = conn.uid("MOVE", uid, _encode_mailbox(dest_folder))
        if typ != "OK":
            return MoveResult(moved=False, new_uid=None, error=f"MOVE failed: {resp!r}")
        # Some servers return the new UID in the response; we don't parse it.
        return MoveResult(moved=True, new_uid=None)

    # Fallback path for servers without MOVE: COPY + flag deleted + expunge.
    typ, resp = conn.uid("COPY", uid, _encode_mailbox(dest_folder))
    if typ != "OK":
        return MoveResult(moved=False, new_uid=None, error=f"COPY failed: {resp!r}")
    typ, _ = conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    if typ != "OK":
        return MoveResult(moved=False, new_uid=None, error="STORE \\Deleted failed")
    conn.expunge()
    return MoveResult(moved=True, new_uid=None)

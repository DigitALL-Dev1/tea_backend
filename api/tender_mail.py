"""Email chat with a tender's suppliers and partners: send via Gmail SMTP, pull replies via Gmail IMAP,
with file attachments both ways.
Uses SMTP_HOST/SMTP_PORT/SMTP_USERNAME/SMTP_PASSWORD/SMTP_FROM from .env (a Gmail app password
works for both SMTP and IMAP). IMAP_HOST defaults to imap.gmail.com.
Only replies whose In-Reply-To/References point at an email we sent are shown, so threads for
different tenders with the same company stay separate.
"""
import asyncio
import imaplib
import json
import mimetypes
import os
import re
import smtplib
import uuid
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr, parsedate_to_datetime
from typing import List, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from api.auth import get_current_user
from api.optin_partners import UPLOAD_ROOT, _tender, db
from api.suppliers import db as _suppliers_db

router = APIRouter()
Kind = Literal["supplier", "partner"]

MAIL_DIR = os.path.join(UPLOAD_ROOT, "mail")
os.makedirs(MAIL_DIR, exist_ok=True)
MAIL_URL = "/uploads/mail"
ATTACH_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".txt",
              ".png", ".jpg", ".jpeg", ".webp", ".zip"}
MAX_ATTACH_BYTES = 20 * 1024 * 1024  # Gmail rejects messages over 25 MB once encoded


def init_table():
    conn = db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tender_emails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            approved_tender_id INTEGER NOT NULL,
            contact_kind TEXT NOT NULL CHECK (contact_kind IN ('supplier', 'partner')),
            contact_id INTEGER NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('out', 'in')),
            from_addr TEXT NOT NULL,
            to_addr TEXT NOT NULL,
            subject TEXT,
            body TEXT,
            attachments TEXT,
            message_id TEXT NOT NULL,
            in_reply_to TEXT,
            sent_by_user_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (approved_tender_id, contact_kind, contact_id, message_id)
        )
    """)
    # supplier_emails is superseded by tender_emails: copy its rows across, then drop it.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='supplier_emails'").fetchone():
        conn.execute("BEGIN")
        conn.execute("""
            INSERT OR IGNORE INTO tender_emails (approved_tender_id, contact_kind, contact_id, direction,
                from_addr, to_addr, subject, body, attachments, message_id, in_reply_to, sent_by_user_id, created_at)
            SELECT approved_tender_id, 'supplier', supplier_id, direction, from_addr, to_addr, subject, body,
                '[]', message_id, in_reply_to, sent_by_user_id, created_at
            FROM supplier_emails
        """)
        conn.execute("DROP TABLE supplier_emails")
        conn.execute("COMMIT")
    conn.close()


init_table()


def _mail_config() -> dict:
    cfg = {
        "smtp_host": os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        "smtp_port": int(os.getenv("SMTP_PORT", "465").strip() or 465),
        "imap_host": os.getenv("IMAP_HOST", "imap.gmail.com").strip(),
        "user": os.getenv("SMTP_USERNAME", "").strip(),
        "password": os.getenv("SMTP_PASSWORD", "").strip(),
    }
    cfg["from"] = os.getenv("SMTP_FROM", "").strip() or cfg["user"]
    if not cfg["user"] or not cfg["password"]:
        raise HTTPException(503, "Email is not set up: add SMTP_USERNAME and SMTP_PASSWORD to tea_backend/.env")
    if "@" not in cfg["user"]:
        # Gmail / Google Workspace logins are the full address; a bare name makes Gmail drop the
        # connection ("Connection unexpectedly closed"). Fall back to the From address.
        if "@" not in cfg["from"]:
            raise HTTPException(503, "SMTP_USERNAME in tea_backend/.env must be the full email address")
        cfg["user"] = cfg["from"]
    return cfg


def _contact(conn, kind: str, approved_id: int, contact_id: int) -> tuple[str, str | None]:
    """(name, email) of the supplier, or of a partner that is on this tender."""
    if kind == "supplier":
        sconn = _suppliers_db()
        try:
            s = sconn.execute("SELECT name, contact_email FROM suppliers WHERE id = ?", (contact_id,)).fetchone()
        finally:
            sconn.close()
        if not s:
            raise HTTPException(404, "Supplier not found")
        return s["name"], s["contact_email"]
    row = conn.execute(
        """SELECT p.company, p.contact_email FROM tender_partners tp JOIN partners p ON p.id = tp.partner_id
           WHERE tp.approved_tender_id = ? AND tp.partner_id = ?""",
        (approved_id, contact_id),
    ).fetchone()
    if not row:
        raise HTTPException(404, "This partner is not on this tender")
    return row["company"], (row["contact_email"] or "").strip() or None


def _require_email(name: str, email: str | None) -> str:
    if not email:
        raise HTTPException(400, f"{name} has no email address. Add one on the Partners page first.")
    return email


def _thread(conn, approved_id: int, kind: str, contact_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM tender_emails WHERE approved_tender_id = ? AND contact_kind = ? AND contact_id = ?
           ORDER BY created_at, id""",
        (approved_id, kind, contact_id),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["attachments"] = json.loads(d["attachments"] or "[]")
        out.append(d)
    return out


def _open(conn_user: dict, approved_id: int, kind: str, contact_id: int):
    conn = db()
    _tender(conn, approved_id, conn_user)
    name, email = _contact(conn, kind, approved_id, contact_id)
    return conn, name, email


def _store_file(filename: str, data: bytes) -> dict:
    ext = os.path.splitext(filename)[1].lower()
    stored = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(MAIL_DIR, stored), "wb") as f:
        f.write(data)
    return {
        "name": filename,
        "url": f"{MAIL_URL}/{stored}",
        "size": len(data),
        "content_type": mimetypes.guess_type(filename)[0] or "application/octet-stream",
    }


def _safe_name(filename: str | None) -> str:
    name = os.path.basename((filename or "").replace("\\", "/")).strip() or "attachment"
    return re.sub(r"[\x00-\x1f]", "", name)[:150]


def _smtp_send(cfg: dict, msg: EmailMessage) -> None:
    if cfg["smtp_port"] == 465:
        with smtplib.SMTP_SSL(cfg["smtp_host"], 465, timeout=60) as s:
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
    else:
        with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=60) as s:
            s.starttls()
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)


_QUOTE_START = re.compile(r"^(On .+wrote:|-----Original Message-----|From: .+)$", re.IGNORECASE)


def _plain_body(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", text)
    lines = []
    for line in text.splitlines():
        if _QUOTE_START.match(line.strip()):
            break
        if not line.startswith(">"):
            lines.append(line)
    return "\n".join(lines).strip()


def _imap_fetch_replies(
    cfg: dict, from_email: str, since: datetime, our_ids: set[str], known_ids: set[str]
) -> list[dict]:
    """New messages from `from_email` since `since` that reply to one of our sent Message-IDs.
    Their attachments (allowed types only) are saved to disk."""
    found = []
    with imaplib.IMAP4_SSL(cfg["imap_host"], timeout=60) as m:
        m.login(cfg["user"], cfg["password"])
        m.select("INBOX", readonly=True)
        typ, data = m.search(None, "FROM", f'"{from_email}"', "SINCE", since.strftime("%d-%b-%Y"))
        if typ != "OK":
            return found
        for num in data[0].split():
            typ, parts = m.fetch(num, "(BODY.PEEK[])")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            msg = message_from_bytes(parts[0][1], policy=policy.default)
            message_id = (msg.get("Message-ID") or "").strip()
            if not message_id or message_id in known_ids:
                continue
            refs = set(f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}".split())
            if not refs & our_ids:
                continue
            try:
                sent_at = parsedate_to_datetime(msg["Date"]).astimezone(timezone.utc)
            except (TypeError, ValueError):
                sent_at = datetime.now(timezone.utc)
            attachments = []
            for part in msg.iter_attachments():
                name = _safe_name(part.get_filename())
                payload = part.get_payload(decode=True)
                if payload and os.path.splitext(name)[1].lower() in ATTACH_EXT and len(payload) <= MAX_ATTACH_BYTES:
                    attachments.append(_store_file(name, payload))
            found.append({
                "created_at": sent_at.strftime("%Y-%m-%d %H:%M:%S"),
                "message_id": message_id,
                "in_reply_to": (msg.get("In-Reply-To") or "").strip() or None,
                "from_addr": parseaddr(msg.get("From", ""))[1],
                "to_addr": parseaddr(msg.get("To", ""))[1],
                "subject": str(msg.get("Subject", "")),
                "body": _plain_body(msg),
                "attachments": attachments,
            })
    return found


@router.get("/{kind}/{approved_id}/{contact_id}")
async def get_thread(kind: Kind, approved_id: int, contact_id: int, current_user: dict = Depends(get_current_user)):
    """Stored conversation only – no Gmail call."""
    conn, _, _ = _open(current_user, approved_id, kind, contact_id)
    out = _thread(conn, approved_id, kind, contact_id)
    conn.close()
    return out


@router.post("/{kind}/{approved_id}/{contact_id}/send")
async def send_email(
    kind: Kind,
    approved_id: int,
    contact_id: int,
    subject: str = Form(..., min_length=1, max_length=300),
    body: str = Form(""),
    files: List[UploadFile] = File(default=[]),
    current_user: dict = Depends(get_current_user),
):
    """Send an email (optionally with attachments). Follow-ups are threaded onto the last message."""
    if not body.strip() and not files:
        raise HTTPException(400, "Write a message or attach a file")
    conn, name, email = _open(current_user, approved_id, kind, contact_id)
    to_addr = _require_email(name, email)
    thread = _thread(conn, approved_id, kind, contact_id)
    conn.close()
    cfg = _mail_config()

    uploads: list[tuple[str, bytes]] = []
    total = 0
    for f in files:
        fname = _safe_name(f.filename)
        ext = os.path.splitext(fname)[1].lower()
        if ext not in ATTACH_EXT:
            raise HTTPException(400, f"'{fname}': file type '{ext or 'unknown'}' can't be attached")
        data = await f.read()
        total += len(data)
        if total > MAX_ATTACH_BYTES:
            raise HTTPException(413, "Attachments are over 20 MB in total")
        uploads.append((fname, data))

    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = to_addr
    msg["Subject"] = subject.strip()
    message_id = make_msgid(domain=cfg["user"].split("@")[-1])
    msg["Message-ID"] = message_id
    in_reply_to = thread[-1]["message_id"] if thread else None
    if thread:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = " ".join(t["message_id"] for t in thread)
    msg.set_content(body)
    for fname, data in uploads:
        maintype, _, subtype = (mimetypes.guess_type(fname)[0] or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=fname)

    try:
        await asyncio.to_thread(_smtp_send, cfg, msg)
    except smtplib.SMTPAuthenticationError:
        raise HTTPException(503, "Gmail rejected the login – check SMTP_USERNAME / SMTP_PASSWORD (use a Gmail app password)")
    except smtplib.SMTPServerDisconnected:
        raise HTTPException(503, "Gmail closed the connection during login – check that SMTP_USERNAME is the full "
                                 "email address and SMTP_PASSWORD is its app password")
    except (smtplib.SMTPException, OSError) as exc:
        raise HTTPException(502, f"Could not send the email: {exc}")

    attachments = [_store_file(fname, data) for fname, data in uploads]
    conn = db()
    conn.execute(
        """INSERT INTO tender_emails (approved_tender_id, contact_kind, contact_id, direction, from_addr,
           to_addr, subject, body, attachments, message_id, in_reply_to, sent_by_user_id)
           VALUES (?, ?, ?, 'out', ?, ?, ?, ?, ?, ?, ?, ?)""",
        (approved_id, kind, contact_id, cfg["from"], to_addr, msg["Subject"], body,
         json.dumps(attachments), message_id, in_reply_to, current_user["id"]),
    )
    out = _thread(conn, approved_id, kind, contact_id)
    conn.close()
    return out


@router.post("/{kind}/{approved_id}/{contact_id}/sync")
async def sync_replies(kind: Kind, approved_id: int, contact_id: int, current_user: dict = Depends(get_current_user)):
    """Read the Gmail inbox for new replies to this thread and store them (with attachments)."""
    conn, name, email = _open(current_user, approved_id, kind, contact_id)
    thread = _thread(conn, approved_id, kind, contact_id)
    conn.close()
    sent = [t for t in thread if t["direction"] == "out"]
    if not sent or not email:
        return thread

    cfg = _mail_config()
    since = datetime.fromisoformat(sent[0]["created_at"]) - timedelta(days=1)
    try:
        replies = await asyncio.to_thread(
            _imap_fetch_replies, cfg, email, since,
            {t["message_id"] for t in sent}, {t["message_id"] for t in thread},
        )
    except imaplib.IMAP4.error:
        raise HTTPException(503, "Gmail rejected the IMAP login – check the app password and that IMAP is enabled")
    except OSError as exc:
        raise HTTPException(502, f"Could not read the inbox: {exc}")

    conn = db()
    for r in replies:
        conn.execute(
            """INSERT OR IGNORE INTO tender_emails (approved_tender_id, contact_kind, contact_id, direction,
               from_addr, to_addr, subject, body, attachments, message_id, in_reply_to, created_at)
               VALUES (?, ?, ?, 'in', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (approved_id, kind, contact_id, r["from_addr"], r["to_addr"], r["subject"], r["body"],
             json.dumps(r["attachments"]), r["message_id"], r["in_reply_to"], r["created_at"]),
        )
    out = _thread(conn, approved_id, kind, contact_id)
    conn.close()
    return out

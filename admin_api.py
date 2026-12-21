"""Private HSBG API-access request intake and admin read API.

All admin routes fail closed until Cloudflare Access JWT verification is
configured. Request records are stored in a private SQLite database; client IPs
are keyed-hashed for the daily abuse limit rather than stored in clear text.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import uuid4

import jwt
import requests
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

router = APIRouter()
_logger = logging.getLogger("hsbg.admin")
_db_init_lock = threading.Lock()
_db_ready_paths: set[str] = set()
_jwks_clients: dict[str, jwt.PyJWKClient] = {}
_jwks_lock = threading.Lock()
API_GUIDE_URL = "https://github.com/oriolcot/HSBG/blob/main/docs/wiki/API-access.md"


class AccessRequestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    project: str = Field(min_length=2, max_length=100)
    email: str = Field(min_length=6, max_length=254)
    url: str | None = Field(default=None, max_length=300)
    purpose: str = Field(min_length=10, max_length=3000)
    credit: bool

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", value):
            raise ValueError("Enter a valid email address")
        return value

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Project URL must be a public HTTP or HTTPS URL")
        return value

    @field_validator("credit")
    @classmethod
    def require_credit_consent(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Attribution consent is required")
        return value


class AdminDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    response: str | None = Field(default=None, min_length=10, max_length=3000)


class ApiSearchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    btags: str = Field(min_length=1, max_length=700)
    mode: str = Field(default="battlegrounds", pattern="^(battlegrounds|battlegroundsduo)$")
    region: str = Field(default="US", pattern="^(EU|US|AP)$")
    season: str = Field(default="current", max_length=12)


class ApiCareerPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    btag: str = Field(min_length=2, max_length=48)
    mode: str = Field(default="battlegrounds", pattern="^(battlegrounds|battlegroundsduo)$")
    region: str = Field(default="US", pattern="^(EU|US|AP)$")


_EMAIL_RE = re.compile(r"^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$")


def _configured_db_path() -> Path:
    value = os.getenv("HSBG_ADMIN_DB_PATH", "").strip()
    if not value:
        raise HTTPException(status_code=503, detail="Request intake is not configured.")
    path = Path(value)
    if not path.is_absolute():
        raise HTTPException(status_code=503, detail="Request intake is not configured.")
    return path


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


@contextmanager
def _database(path: Path):
    """Always close SQLite connections; the connection context alone does not."""
    connection = _connect(path)
    try:
        yield connection
    finally:
        connection.close()


def initialize_database() -> None:
    """Create the private database at service startup when configured."""
    raw_path = os.getenv("HSBG_ADMIN_DB_PATH", "").strip()
    if not raw_path:
        return
    path = Path(raw_path)
    if not path.is_absolute():
        raise RuntimeError("HSBG_ADMIN_DB_PATH must be an absolute path")
    with _db_init_lock:
        if str(path) in _db_ready_paths:
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        with _database(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS api_access_requests (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    project TEXT NOT NULL,
                    url TEXT,
                    purpose TEXT NOT NULL,
                    credit INTEGER NOT NULL CHECK (credit = 1),
                    ip_digest TEXT NOT NULL,
                    submitted_day TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'declined')),
                    decision TEXT,
                    decision_id TEXT,
                    response TEXT,
                    decided_at TEXT,
                    email_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS api_access_requests_status_created
                    ON api_access_requests(status, created_at DESC);
                CREATE TABLE IF NOT EXISTS api_request_ip_limits (
                    ip_digest TEXT NOT NULL,
                    submitted_day TEXT NOT NULL,
                    request_count INTEGER NOT NULL CHECK (request_count BETWEEN 1 AND 5),
                    PRIMARY KEY (ip_digest, submitted_day)
                );
                CREATE TABLE IF NOT EXISTS api_credentials (
                    id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE REFERENCES api_access_requests(id),
                    key_hash TEXT NOT NULL UNIQUE, key_prefix TEXT NOT NULL, encrypted_key TEXT,
                    active INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0,1)), created_at TEXT NOT NULL, revoked_at TEXT
                );
                CREATE TABLE IF NOT EXISTS api_access_request_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL REFERENCES api_access_requests(id),
                    event_type TEXT NOT NULL, email_id TEXT, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS api_key_rate_limits (
                    credential_id TEXT PRIMARY KEY REFERENCES api_credentials(id), window_minute INTEGER NOT NULL,
                    request_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS api_usage (
                    credential_id TEXT NOT NULL REFERENCES api_credentials(id), day TEXT NOT NULL, endpoint TEXT NOT NULL,
                    request_count INTEGER NOT NULL, PRIMARY KEY(credential_id,day,endpoint)
                );
            """)
            columns = {r[1] for r in connection.execute("PRAGMA table_info(api_access_requests)")}
            for name in ("decision", "decision_id", "response", "decided_at", "email_id", "archived_at"):
                if name not in columns:
                    connection.execute(f"ALTER TABLE api_access_requests ADD COLUMN {name} TEXT")
            credential_columns = {r[1] for r in connection.execute("PRAGMA table_info(api_credentials)")}
            if "encrypted_key" not in credential_columns:
                connection.execute("ALTER TABLE api_credentials ADD COLUMN encrypted_key TEXT")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _db_ready_paths.add(str(path))


def _ensure_database() -> Path:
    path = _configured_db_path()
    try:
        initialize_database()
    except (OSError, sqlite3.Error, RuntimeError) as error:
        raise HTTPException(status_code=503, detail="Request storage is temporarily unavailable.") from error
    return path


def _ip_pepper() -> bytes:
    pepper = os.getenv("HSBG_REQUEST_IP_PEPPER", "").encode("utf-8")
    if len(pepper) < 32:
        raise HTTPException(status_code=503, detail="Request intake is not configured.")
    return pepper


def _source_ip(request: Request) -> str:
    # The service must remain bound to loopback behind the configured reverse
    # proxy, which overwrites X-Real-IP. Never trust arbitrary X-Forwarded-For.
    value = request.headers.get("x-real-ip", "").strip()
    if not value and request.client:
        value = request.client.host
    try:
        return ipaddress.ip_address(value).compressed
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Unable to determine client address.") from error


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_access_request(payload: AccessRequestPayload, source_ip: str,
                          now: datetime | None = None) -> dict[str, Any]:
    path = _ensure_database()
    pepper = _ip_pepper()
    try:
        normalized_ip = ipaddress.ip_address(source_ip).compressed
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Unable to determine client address.") from error
    digest = hmac.new(pepper, normalized_ip.encode("ascii"), hashlib.sha256).hexdigest()
    now = now or _utc_now()
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    timestamp = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    day = now.astimezone(timezone.utc).date().isoformat()
    request_id = uuid4().hex
    try:
        with _database(path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM api_request_ip_limits WHERE submitted_day < date(?, '-30 days')", (day,))
            row = connection.execute(
                "SELECT request_count FROM api_request_ip_limits WHERE ip_digest = ? AND submitted_day = ?",
                (digest, day),
            ).fetchone()
            if row and row["request_count"] >= 5:
                connection.rollback()
                raise HTTPException(status_code=429, detail="Daily API access request limit reached. Try again tomorrow.")
            if row:
                connection.execute(
                    "UPDATE api_request_ip_limits SET request_count = request_count + 1 WHERE ip_digest = ? AND submitted_day = ?",
                    (digest, day),
                )
            else:
                connection.execute(
                    "INSERT INTO api_request_ip_limits(ip_digest, submitted_day, request_count) VALUES (?, ?, 1)",
                    (digest, day),
                )
            connection.execute("""
                INSERT INTO api_access_requests
                    (id, email, project, url, purpose, credit, ip_digest, submitted_day, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'pending', ?, ?)
            """, (request_id, payload.email, payload.project, payload.url, payload.purpose,
                  digest, day, timestamp, timestamp))
            connection.commit()
    except HTTPException:
        raise
    except sqlite3.Error as error:
        raise HTTPException(status_code=503, detail="Request intake is temporarily unavailable.") from error
    return {"id": request_id, "status": "pending", "createdAt": timestamp}


def _team_domain() -> str:
    value = os.getenv("HSBG_ACCESS_TEAM_DOMAIN", "").strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com", value):
        raise HTTPException(status_code=503, detail="Admin access is not configured.")
    return value


def _jwks_client(team_domain: str) -> jwt.PyJWKClient:
    with _jwks_lock:
        client = _jwks_clients.get(team_domain)
        if client is None:
            client = jwt.PyJWKClient(
                f"https://{team_domain}/cdn-cgi/access/certs",
                cache_jwk_set=True,
                lifespan=300,
                timeout=5,
            )
            _jwks_clients[team_domain] = client
        return client


def require_access_admin(request: Request) -> dict[str, Any]:
    team_domain = _team_domain()
    audience = os.getenv("HSBG_ADMIN_ACCESS_AUD", "").strip()
    allowed_email = os.getenv("HSBG_ADMIN_EMAIL", "").strip().lower()
    if not audience or not _EMAIL_RE.fullmatch(allowed_email):
        raise HTTPException(status_code=503, detail="Admin access is not configured.")
    token = request.headers.get("cf-access-jwt-assertion", "")
    if not token or len(token) > 8192:
        raise HTTPException(status_code=401, detail="Authentication required.")
    try:
        signing_key = _jwks_client(team_domain).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=f"https://{team_domain}",
            options={"require": ["exp", "iat", "iss", "aud", "email"]},
        )
    except (jwt.PyJWTError, OSError, TimeoutError) as error:
        raise HTTPException(status_code=401, detail="Authentication required.") from error
    except Exception as error:
        # JWKS transport/format failures are fail-closed without exposing details.
        raise HTTPException(status_code=503, detail="Admin authentication is temporarily unavailable.") from error
    email = claims.get("email")
    if not isinstance(email, str) or not hmac.compare_digest(email.lower(), allowed_email):
        raise HTTPException(status_code=403, detail="Access denied.")
    return claims


def require_same_origin_json(request: Request) -> None:
    expected = os.getenv("HSBG_ADMIN_ORIGIN", "").strip().rstrip("/")
    if not expected:
        raise HTTPException(status_code=503, detail="Admin access is not configured.")
    if request.headers.get("origin", "").rstrip("/") != expected:
        raise HTTPException(status_code=403, detail="Request origin not allowed.")
    fetch_site = request.headers.get("sec-fetch-site", "").lower()
    if fetch_site and fetch_site not in {"same-origin", "same-site", "none"}:
        raise HTTPException(status_code=403, detail="Cross-site request not allowed.")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="JSON requests only.")


def _fernet() -> Fernet:
    value = os.getenv("HSBG_API_KEY_ENCRYPTION_KEY", "").strip().encode("ascii", errors="ignore")
    try:
        return Fernet(value)
    except (ValueError, TypeError) as error:
        raise HTTPException(503, "Admin API key delivery is not configured.") from error


def _new_api_key() -> str:
    return "hsbg_live_" + secrets.token_urlsafe(32)


def _decrypt_api_key(encrypted: str | None) -> str:
    if not encrypted:
        raise HTTPException(503, "The pending API key cannot be recovered. Contact the maintainer.")
    try:
        return _fernet().decrypt(encrypted.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, UnicodeError) as error:
        raise HTTPException(503, "The pending API key cannot be recovered. Check the encryption key configuration.") from error


def _resend_config():
    key, sender = os.getenv("RESEND_API_KEY", "").strip(), os.getenv("HSBG_EMAIL_FROM", "").strip()
    if not key or "@" not in sender or sender.rsplit("@", 1)[1].lower() != "hsbg.win" or any(c.isspace() or c in "<>" for c in sender):
        raise HTTPException(503, "Admin email workflow is not configured.")
    return key, sender



def _email_content(action: str, row: sqlite3.Row | dict[str, Any], api_key: str | None,
                   message: str | None) -> tuple[str, str, str]:
    project = html.escape(row["project"])
    guide_plain = "API guide: " + API_GUIDE_URL
    guide_markup = f'<p><a href="{API_GUIDE_URL}">Read the HSBG API guide</a></p>'
    if action == "approve":
        subject = "Your HSBG API access request is approved"
        plain = (f"Your request for {row['project']} is approved. API key: {api_key}" + chr(10) +
                 "Send it as an Authorization: Bearer token to /api/v1 endpoints (10 requests per minute). "
                 "Keep it secret; do not place it in browser code." + chr(10) + guide_plain)
        markup = (f"<p>Your request for <strong>{project}</strong> is approved.</p>"
                  f"<p>API key: <code>{html.escape(api_key or '')}</code></p>"
                  "<p>Keep it secret; do not put it in browser code.</p>" + guide_markup)
    else:
        answer = message or "Thanks for your interest. I cannot approve this API access request at this time."
        subject = ("A message about your HSBG API access request" if action == "custom"
                   else "Update on your HSBG API access request")
        plain = answer + chr(10) + guide_plain
        markup = "<p>" + html.escape(answer).replace("\\n", "<br>") + "</p>" + guide_markup
    return subject, plain, markup

def _send_email(to: str, subject: str, text_body: str, html_body: str, idem: str) -> str:
    api_key, sender = _resend_config()
    try:
        response = requests.post("https://api.resend.com/emails",
            headers={"Authorization": "Bearer " + api_key, "Idempotency-Key": idem},
            json={"from": sender, "to": [to], "subject": subject, "text": text_body, "html": html_body},
            timeout=(5, 15))
        if response.status_code not in (200, 201):
            raise HTTPException(502, "Email failed; retry the same action.")
        result = response.json().get("id")
        if not isinstance(result, str) or not result:
            raise HTTPException(502, "Email response invalid; retry the same action.")
        return result
    except HTTPException:
        raise
    except (requests.RequestException, ValueError) as exc:
        raise HTTPException(502, "Email delivery was not confirmed; retry the same action.") from exc


def _notify_admin_of_access_request(payload: AccessRequestPayload, request_id: str) -> None:
    """Send a private, best-effort notice after the request is durably stored."""
    recipient = (os.getenv("HSBG_ADMIN_NOTIFICATION_EMAIL")
                 or os.getenv("HSBG_ADMIN_EMAIL", "")).strip().lower()
    if not _EMAIL_RE.fullmatch(recipient):
        _logger.warning("New API request notification skipped: recipient is not configured (request_id=%s).", request_id)
        return

    project = html.escape(payload.project)
    contact = html.escape(payload.email)
    purpose = html.escape(payload.purpose).replace("\n", "<br>")
    subject = "New HSBG API access request"
    text_body = (
        "A new HSBG API access request has arrived.\n\n"
        f"Project: {payload.project}\n"
        f"Contact: {payload.email}\n\n"
        f"Purpose:\n{payload.purpose}\n\n"
        "Review and respond in the private admin panel: https://admin.hsbg.win/admin"
    )
    html_body = (
        "<p>A new HSBG API access request has arrived.</p>"
        f"<p><strong>Project:</strong> {project}<br>"
        f"<strong>Contact:</strong> <a href=\"mailto:{contact}\">{contact}</a></p>"
        f"<p><strong>Purpose</strong><br>{purpose}</p>"
        '<p><a href="https://admin.hsbg.win/admin">Review this request in the private admin panel</a></p>'
    )
    idem = "hsbg-request-" + request_id
    try:
        _send_email(recipient, subject, text_body, html_body, idem)
    except HTTPException:
        # The request is already stored and must remain successful for the requester.
        # Keep PII and provider response bodies out of the application log.
        _logger.warning("New API request notification failed; review the private inbox (request_id=%s).", request_id)


def decide_request(request_id: str, action: str, message: str | None = None):
    if action == "custom" and (not message or len(message.strip()) < 10):
        raise HTTPException(422, "Custom response must contain at least 10 characters.")
    if action == "decline" and message is not None and len(message.strip()) < 10:
        raise HTTPException(422, "Decline response must contain at least 10 characters.")
    cipher = _fernet() if action == "approve" else None
    path, now = _ensure_database(), _utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")
    key = None
    try:
        with _database(path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM api_access_requests WHERE id=?", (request_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Request not found.")
            if row["status"] in {"approved", "declined"}:
                if row["decision"] == action and row["email_id"]:
                    return {"status": row["status"], "message": "Already completed."}
                raise HTTPException(409, "Request already has a final decision.")
            if row["decision"] and (row["decision"] != action or (row["response"] or None) != (message or None)):
                raise HTTPException(409, "Another action is pending; retry that same action.")
            if not row["decision"]:
                decision_id = uuid4().hex
                db.execute("UPDATE api_access_requests SET decision=?,decision_id=?,response=?,updated_at=? WHERE id=?",
                           (action, decision_id, message, now, request_id))
                if action == "approve":
                    key = _new_api_key()
                    encrypted_key = cipher.encrypt(key.encode("ascii")).decode("ascii")
                    db.execute("INSERT OR IGNORE INTO api_credentials(id,request_id,key_hash,key_prefix,encrypted_key,active,created_at) VALUES(?,?,?,?,?,0,?)",
                        (uuid4().hex, request_id, hashlib.sha256(key.encode()).hexdigest(), key[:18], encrypted_key, now))
            else:
                decision_id = row["decision_id"]
            if action == "approve" and row["decision"]:
                credential = db.execute("SELECT encrypted_key FROM api_credentials WHERE request_id=?", (request_id,)).fetchone()
                key = _decrypt_api_key(credential["encrypted_key"] if credential else None)
            row = db.execute("SELECT * FROM api_access_requests WHERE id=?", (request_id,)).fetchone()
            db.commit()
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(503, "Admin data is temporarily unavailable.") from exc

    subject, text_body, html_body = _email_content(action, row, key, message)
    idem = "hsbg-" + hashlib.sha256(("hsbg-action:" + decision_id).encode()).hexdigest()
    email_id = _send_email(row["email"], subject, text_body, html_body, idem)
    try:
        with _database(path) as db:
            db.execute("BEGIN IMMEDIATE")
            if action == "custom":
                db.execute("INSERT INTO api_access_request_events(request_id,event_type,email_id,created_at) VALUES(?, 'custom_response', ?, ?)",
                           (request_id, email_id, now))
                db.execute("UPDATE api_access_requests SET status='pending',decision=NULL,decision_id=NULL,response=NULL,email_id=?,updated_at=? WHERE id=? AND status='pending'",
                           (email_id, now, request_id))
                status = "pending"
            else:
                status = "approved" if action == "approve" else "declined"
                db.execute("UPDATE api_access_requests SET status=?,email_id=?,decided_at=?,updated_at=? WHERE id=? AND status='pending'",
                           (status, email_id, now, now, request_id))
                if key:
                    db.execute("UPDATE api_credentials SET active=1,encrypted_key=NULL WHERE request_id=?", (request_id,))
                db.execute("INSERT INTO api_access_request_events(request_id,event_type,email_id,created_at) VALUES(?,?,?,?)",
                           (request_id, action, email_id, now))
            db.commit()
    except sqlite3.Error as exc:
        raise HTTPException(503, "Email accepted but decision recording failed; retry the same action.") from exc
    return {"status": status, "message": "Email sent successfully."}


@router.post("/admin/api/requests/{request_id}/approve")
def admin_approve(request_id: str, request: Request,
                  _: dict[str, Any] = Depends(require_access_admin),
                  __: None = Depends(require_same_origin_json)):
    return decide_request(request_id, "approve")


@router.post("/admin/api/requests/{request_id}/decline")
def admin_decline(request_id: str, payload: AdminDecisionPayload, request: Request,
                  _: dict[str, Any] = Depends(require_access_admin),
                  __: None = Depends(require_same_origin_json)):
    return decide_request(request_id, "decline", payload.response)


@router.post("/admin/api/requests/{request_id}/custom-response")
def admin_custom(request_id: str, payload: AdminDecisionPayload, request: Request,
                 _: dict[str, Any] = Depends(require_access_admin),
                 __: None = Depends(require_same_origin_json)):
    return decide_request(request_id, "custom", payload.response)


def require_api_key(request: Request) -> dict[str, str]:
    authorization = request.headers.get("authorization", "")
    match = re.fullmatch(r"Bearer (hsbg_live_[A-Za-z0-9_-]{43})", authorization)
    if not match:
        raise HTTPException(401, "A valid HSBG API key is required.")
    key_hash = hashlib.sha256(match.group(1).encode("ascii")).hexdigest()
    path = _ensure_database()
    now = int(datetime.now(timezone.utc).timestamp())
    minute = now // 60
    day = datetime.now(timezone.utc).date().isoformat()
    try:
        with _database(path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM api_credentials WHERE key_hash=? AND active=1 AND revoked_at IS NULL",
                             (key_hash,)).fetchone()
            if not row:
                db.rollback()
                raise HTTPException(401, "A valid HSBG API key is required.")
            credential_id = row["id"]
            limit = db.execute("SELECT window_minute,request_count FROM api_key_rate_limits WHERE credential_id=?",
                               (credential_id,)).fetchone()
            if limit and limit["window_minute"] == minute and limit["request_count"] >= 10:
                db.rollback()
                raise HTTPException(429, "API key rate limit reached. Try again next minute.")
            if limit and limit["window_minute"] == minute:
                db.execute("UPDATE api_key_rate_limits SET request_count=request_count+1 WHERE credential_id=?",
                           (credential_id,))
            else:
                db.execute("""INSERT INTO api_key_rate_limits(credential_id,window_minute,request_count)
                    VALUES(?,?,1) ON CONFLICT(credential_id) DO UPDATE SET window_minute=excluded.window_minute,request_count=1""",
                           (credential_id, minute))
            endpoint = request.url.path
            db.execute("""INSERT INTO api_usage(credential_id,day,endpoint,request_count) VALUES(?,?,?,1)
                ON CONFLICT(credential_id,day,endpoint) DO UPDATE SET request_count=request_count+1""",
                       (credential_id, day, endpoint))
            db.execute("DELETE FROM api_usage WHERE day < date(?, '-90 days')", (day,))
            db.commit()
    except HTTPException:
        raise
    except sqlite3.Error as error:
        raise HTTPException(503, "API usage tracking is temporarily unavailable.") from error
    request.state.api_key_id = credential_id
    return {"id": credential_id}


@router.post("/admin/api/requests/{request_id}/revoke-key")
def admin_revoke_key(request_id: str, request: Request,
                     _: dict[str, Any] = Depends(require_access_admin),
                     __: None = Depends(require_same_origin_json)):
    path = _ensure_database()
    now = _utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        with _database(path) as db:
            cursor = db.execute("UPDATE api_credentials SET active=0,revoked_at=? WHERE request_id=? AND active=1",
                                (now, request_id))
            if cursor.rowcount != 1:
                raise HTTPException(404, "Active API key not found.")
    except HTTPException:
        raise
    except sqlite3.Error as error:
        raise HTTPException(503, "API key could not be revoked.") from error
    return {"status": "revoked"}


@router.get("/admin/api/usage")
def admin_api_usage(
    response: Response,
    _: dict[str, Any] = Depends(require_access_admin),
):
    response.headers["Cache-Control"] = "no-store"
    path = _ensure_database()
    try:
        with _database(path) as db:
            rows = db.execute("""
                SELECT c.key_prefix, r.project, r.email, u.endpoint, SUM(u.request_count) AS requests,
                       SUM(CASE WHEN u.day=date('now') THEN u.request_count ELSE 0 END) AS today
                FROM api_usage u
                JOIN api_credentials c ON c.id=u.credential_id
                JOIN api_access_requests r ON r.id=c.request_id
                WHERE u.day >= date('now', '-30 days')
                GROUP BY c.id,u.endpoint
                ORDER BY requests DESC LIMIT 200
            """).fetchall()
    except sqlite3.Error as error:
        raise HTTPException(503, "Usage data is temporarily unavailable.") from error
    return {"usage": [dict(row) for row in rows]}


@router.get("/admin/api/keys")
def admin_api_keys(
    response: Response,
    _: dict[str, Any] = Depends(require_access_admin),
):
    """List credential metadata only; the secret API key is never returned."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    path = _ensure_database()
    try:
        with _database(path) as db:
            rows = db.execute("""
                SELECT c.id, c.request_id, c.key_prefix, c.active, c.created_at, c.revoked_at, r.project
                FROM api_credentials c
                JOIN api_access_requests r ON r.id=c.request_id
                ORDER BY c.created_at DESC LIMIT 100
            """).fetchall()
    except sqlite3.Error as error:
        raise HTTPException(status_code=503, detail="API key data is temporarily unavailable.") from error
    return {"keys": [dict(row) for row in rows]}


@router.post("/api/access-requests", status_code=201)
def submit_access_request(payload: AccessRequestPayload, request: Request,
                          background_tasks: BackgroundTasks):
    result = create_access_request(payload, _source_ip(request))
    background_tasks.add_task(_notify_admin_of_access_request, payload, result["id"])
    return result


@router.get("/admin", include_in_schema=False)
def admin_page(_: dict[str, Any] = Depends(require_access_admin)):
    return FileResponse(
        Path(__file__).resolve().parent / "admin.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@router.get("/admin/api/requests")
def admin_list_requests(
    response: Response,
    status: str | None = Query(default="pending", pattern="^(pending|approved|declined|archived|all)$"),
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    _: dict[str, Any] = Depends(require_access_admin),
):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    path = _ensure_database()
    try:
        with _database(path) as connection:
            if status == "all":
                rows = connection.execute(
                    "SELECT r.id, r.email, r.project, r.url, r.purpose, r.credit, r.status, r.decision, r.response, "
                    "r.created_at, r.updated_at, r.archived_at, c.key_prefix, c.active AS key_active "
                    "FROM api_access_requests r LEFT JOIN api_credentials c ON c.request_id=r.id "
                    "WHERE r.archived_at IS NULL ORDER BY r.created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            elif status == "archived":
                rows = connection.execute(
                    "SELECT r.id, r.email, r.project, r.url, r.purpose, r.credit, r.status, r.decision, r.response, "
                    "r.created_at, r.updated_at, r.archived_at, c.key_prefix, c.active AS key_active "
                    "FROM api_access_requests r LEFT JOIN api_credentials c ON c.request_id=r.id "
                    "WHERE r.archived_at IS NOT NULL ORDER BY r.archived_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT r.id, r.email, r.project, r.url, r.purpose, r.credit, r.status, r.decision, r.response, "
                    "r.created_at, r.updated_at, r.archived_at, c.key_prefix, c.active AS key_active "
                    "FROM api_access_requests r LEFT JOIN api_credentials c ON c.request_id=r.id "
                    "WHERE r.status = ? AND r.archived_at IS NULL ORDER BY r.created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
    except sqlite3.Error as error:
        raise HTTPException(status_code=503, detail="Admin data is temporarily unavailable.") from error
    return {"requests": [dict(row) for row in rows]}

@router.post("/admin/api/requests/{request_id}/archive")
def admin_archive_request(request_id: str, request: Request,
                         _: dict[str, Any] = Depends(require_access_admin),
                         __: None = Depends(require_same_origin_json)):
    path = _ensure_database()
    now = _utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        with _database(path) as db:
            cursor = db.execute("UPDATE api_access_requests SET archived_at=?,updated_at=? WHERE id=? AND archived_at IS NULL",
                                (now, now, request_id))
            if cursor.rowcount != 1:
                raise HTTPException(404, "Request not found or already archived.")
    except HTTPException:
        raise
    except sqlite3.Error as error:
        raise HTTPException(503, "Request could not be archived.") from error
    return {"status": "archived"}


@router.post("/admin/api/requests/{request_id}/restore")
def admin_restore_request(request_id: str, request: Request,
                          _: dict[str, Any] = Depends(require_access_admin),
                          __: None = Depends(require_same_origin_json)):
    path = _ensure_database()
    now = _utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        with _database(path) as db:
            cursor = db.execute("UPDATE api_access_requests SET archived_at=NULL,updated_at=? WHERE id=? AND archived_at IS NOT NULL",
                                (now, request_id))
            if cursor.rowcount != 1:
                raise HTTPException(404, "Archived request not found.")
    except HTTPException:
        raise
    except sqlite3.Error as error:
        raise HTTPException(503, "Request could not be restored.") from error
    return {"status": "restored"}


@router.delete("/admin/api/requests/{request_id}")
def admin_delete_request(request_id: str, request: Request,
                         _: dict[str, Any] = Depends(require_access_admin),
                         __: None = Depends(require_same_origin_json)):
    """Permanently remove an archived request and its inactive credential metadata."""
    path = _ensure_database()
    try:
        with _database(path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT archived_at FROM api_access_requests WHERE id=?", (request_id,)).fetchone()
            if not row or not row["archived_at"]:
                raise HTTPException(409, "Archive the request before permanently deleting it.")
            active = db.execute("SELECT 1 FROM api_credentials WHERE request_id=? AND active=1", (request_id,)).fetchone()
            if active:
                raise HTTPException(409, "Revoke the API key before deleting this request.")
            db.execute("DELETE FROM api_access_request_events WHERE request_id=?", (request_id,))
            credential = db.execute("SELECT id FROM api_credentials WHERE request_id=?", (request_id,)).fetchone()
            if credential:
                db.execute("DELETE FROM api_usage WHERE credential_id=?", (credential["id"],))
                db.execute("DELETE FROM api_key_rate_limits WHERE credential_id=?", (credential["id"],))
            db.execute("DELETE FROM api_credentials WHERE request_id=?", (request_id,))
            db.execute("DELETE FROM api_access_requests WHERE id=?", (request_id,))
            db.commit()
    except HTTPException:
        raise
    except sqlite3.Error as error:
        raise HTTPException(503, "Request could not be deleted.") from error
    return {"status": "deleted"}

"""Turnstile-backed browser sessions. Public player data is denied by default.

Only opaque, random session cookies reach the browser. The private SQLite file
stores token digests and aggregate rate counters, never search terms or raw IPs.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()
COOKIE = "__Host-hsbg_browser"
SESSION_SECONDS = 48 * 60 * 60
ACTION = "hsbg_search"
_init_lock = threading.Lock()
_ready: set[str] = set()


def _local(request: Request) -> bool:
    if os.getenv("HSBG_BROWSER_ACCESS_MODE", "enforced") != "local":
        return False
    # A dev flag must never turn a proxied production hostname into an open API.
    try:
        peer_is_local = ipaddress.ip_address(request.client.host).is_loopback
    except (ValueError, AttributeError):
        return False
    return (peer_is_local and request.url.hostname in {"localhost", "127.0.0.1", "::1"}
            and not any(h in request.headers for h in ("x-forwarded-for", "x-real-ip", "cf-connecting-ip")))


def _config() -> dict:
    origins = {o.strip().rstrip("/") for o in os.getenv(
        "HSBG_PUBLIC_ORIGINS", "https://hsbg.win,https://www.hsbg.win").split(",") if o.strip()}
    site_key = os.getenv("HSBG_TURNSTILE_SITE_KEY", "").strip()
    secret = os.getenv("HSBG_TURNSTILE_SECRET_KEY", "").strip()
    # Derive a separate pseudonymization key so setup needs only Turnstile's two keys.
    hash_secret = hmac.new(secret.encode(), b"HSBG browser IP pseudonymization v1", hashlib.sha256).hexdigest()
    config = {
        "origins": origins,
        "site_key": site_key,
        "secret": secret,
        "hash_secret": hash_secret,
        "db": os.getenv("HSBG_BROWSER_DB_PATH", "/var/lib/hsbg-browser/access.sqlite3").strip(),
    }
    valid_origins = all(urlsplit(o).scheme == "https" and urlsplit(o).hostname
                        and not urlsplit(o).username and not urlsplit(o).password
                        and not urlsplit(o).path and not urlsplit(o).query and not urlsplit(o).fragment
                        for o in origins)
    if (not origins or not valid_origins or not config["site_key"] or not config["secret"]
            or len(config["secret"]) < 1 or not Path(config["db"]).is_absolute()
            or os.getenv("HSBG_BROWSER_ACCESS_MODE", "enforced") not in {"enforced", "local"}):
        raise HTTPException(503, "Browser verification is not configured. Please try again later.")
    return config


@contextmanager
def _database(config):
    path = Path(config["db"])
    try:
        with _init_lock:
            if str(path) not in _ready:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
                os.close(fd)
                with closing(sqlite3.connect(path, timeout=3)) as init:
                    init.execute("PRAGMA journal_mode=WAL")
                    init.executescript("""
                        CREATE TABLE IF NOT EXISTS browser_sessions (
                            digest TEXT PRIMARY KEY, expires INTEGER NOT NULL);
                        CREATE INDEX IF NOT EXISTS browser_session_expiry ON browser_sessions(expires);
                        CREATE TABLE IF NOT EXISTS browser_limits (
                            scope TEXT NOT NULL, subject TEXT NOT NULL, bucket INTEGER NOT NULL,
                            count INTEGER NOT NULL, expires INTEGER NOT NULL,
                            PRIMARY KEY(scope,subject,bucket));
                        CREATE INDEX IF NOT EXISTS browser_limit_expiry ON browser_limits(expires);
                        CREATE TABLE IF NOT EXISTS browser_redemptions (
                            digest TEXT PRIMARY KEY, expires INTEGER NOT NULL);
                    """)
                os.chmod(path, 0o600)
                _ready.add(str(path))
        db = sqlite3.connect(path, timeout=3, isolation_level=None)
        try:
            yield db
        finally:
            db.close()
    except (sqlite3.Error, OSError) as error:
        raise HTTPException(503, "Browser verification is temporarily unavailable.") from error


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _ip_subject(request: Request, config) -> str:
    # Uvicorn resolves the client from forwarding headers ONLY for its trusted
    # proxy peers. Do not trust arbitrary X-Real-IP or CF headers here.
    client = request.client.host if request.client else "unknown"
    return hmac.new(config["hash_secret"].encode(), client.encode(), hashlib.sha256).hexdigest()


def _cleanup(db, now):
    for table in ("browser_limits", "browser_sessions", "browser_redemptions"):
        db.execute(f"DELETE FROM {table} WHERE expires <= ?", (now,))


def _consume(db, entries, now):
    """Called in one transaction: quotas are shared across workers/restarts."""
    for scope, subject, seconds, limit in entries:
        bucket = now // seconds
        row = db.execute("SELECT count FROM browser_limits WHERE scope=? AND subject=? AND bucket=?",
                         (scope, subject, bucket)).fetchone()
        if row and row[0] >= limit:
            raise HTTPException(429, "Search limit reached. Please wait before trying again.",
                                headers={"Retry-After": str((bucket + 1) * seconds - now)})
    for scope, subject, seconds, limit in entries:
        db.execute("""INSERT INTO browser_limits(scope,subject,bucket,count,expires) VALUES(?,?,?,1,?)
            ON CONFLICT(scope,subject,bucket) DO UPDATE SET count=count+1""",
                   (scope, subject, now // seconds, (now // seconds + 1) * seconds))


def _session(request: Request, db, now):
    token = request.cookies.get(COOKIE, "")
    if len(token) != 43:
        return None
    digest = _digest(token)
    row = db.execute("SELECT expires FROM browser_sessions WHERE digest=? AND expires>?", (digest, now)).fetchone()
    return (digest, row[0]) if row else None


def _host_allowed(request, config):
    if request.url.netloc not in {urlsplit(o).netloc for o in config["origins"]}:
        raise HTTPException(403, "Browser verification is unavailable on this hostname.")


def _authorize(request: Request, *, polling=False):
    if _local(request):
        request.state.browser_session_id = "local-development"
        return
    config = _config()
    _host_allowed(request, config)
    now = int(time.time())
    with _database(config) as db:
        db.execute("BEGIN IMMEDIATE")
        _cleanup(db, now)
        session = _session(request, db, now)
        if not session:
            raise HTTPException(403, detail={"code": "browser_verification_required",
                "message": "Verify your browser on HSBG, or request an API key for your integration."})
        subject, _ = session
        ip = _ip_subject(request, config)
        if polling:
            limits = [("poll-session", subject, 60, 120), ("poll-ip", ip, 60, 480)]
        else:
            limits = [("search-session", subject, 60, 30), ("search-session-day", subject, 86400, 1000),
                      ("search-ip", ip, 60, 120), ("search-ip-day", ip, 86400, 5000)]
        _consume(db, limits, now)
        db.commit()
    request.state.browser_session_id = subject


def require_browser_search(request: Request):
    return _authorize(request)


def require_browser_poll(request: Request):
    return _authorize(request, polling=True)


@router.get("/web/access")
def browser_access_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    if _local(request):
        return {"verified": True, "expiresInSeconds": 60, "localDevelopment": True}
    config = _config()
    _host_allowed(request, config)
    now = int(time.time())
    with _database(config) as db:
        session = _session(request, db, now)
    if session:
        return {"verified": True, "expiresInSeconds": session[1] - now}
    return {"verified": False, "siteKey": config["site_key"]}


class VerificationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=2048)


@router.post("/web/access/verify")
def verify_browser(payload: VerificationPayload, request: Request, response: Response):
    config = _config()
    _host_allowed(request, config)
    origin = request.headers.get("origin", "")
    if origin not in config["origins"] or urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(403, "Submit browser verification from the HSBG website.")
    now = int(time.time())
    ip = _ip_subject(request, config)
    redemption = _digest(payload.token)
    with _database(config) as db:
        db.execute("BEGIN IMMEDIATE")
        _cleanup(db, now)
        _consume(db, [("verify-ip", ip, 60, 10), ("verify-ip-day", ip, 86400, 100)], now)
        db.commit()
        if db.execute("SELECT 1 FROM browser_redemptions WHERE digest=?", (redemption,)).fetchone():
            raise HTTPException(403, "Verification already used. Please try again.")
    try:
        result = requests.post("https://challenges.cloudflare.com/turnstile/v0/siteverify",
            json={"secret": config["secret"], "response": payload.token},
            timeout=(3, 6), allow_redirects=False)
        result.raise_for_status()
        data = result.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid verification response")
    except (requests.RequestException, ValueError) as error:
        raise HTTPException(503, "Browser verification is unavailable. Please try again.") from error
    if (data.get("success") is not True or data.get("hostname") != urlsplit(origin).hostname
            or data.get("action") != ACTION):
        raise HTTPException(403, "Browser verification failed. Please try again.")
    try:
        issued = datetime.fromisoformat(data["challenge_ts"].replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - issued).total_seconds()
        if not -30 <= age <= 300:
            raise ValueError("Expired challenge")
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        raise HTTPException(403, "Browser verification expired. Please try again.") from error
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with _database(config) as db:
        db.execute("BEGIN IMMEDIATE")
        _cleanup(db, now)
        # Also prevent concurrent redemption while Siteverify converges.
        inserted = db.execute("INSERT OR IGNORE INTO browser_redemptions VALUES(?,?)", (redemption, now + 600))
        if inserted.rowcount != 1:
            raise HTTPException(403, "Verification already used. Please try again.")
        db.execute("INSERT INTO browser_sessions VALUES(?,?)", (_digest(token), now + SESSION_SECONDS))
        db.commit()
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True,
                        samesite="strict", path="/")
    response.headers["Cache-Control"] = "private, no-store"
    return {"verified": True, "expiresInSeconds": SESSION_SECONDS}

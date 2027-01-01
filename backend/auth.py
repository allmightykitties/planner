from __future__ import annotations

import getpass
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import HTTPException, Request, Response, status

from backend.config import Settings
from backend.db import Database

SESSION_COOKIE_NAME = "planner_session"
CSRF_HEADER_NAME = "x-csrf-token"
RATE_LIMIT_WINDOW_SECONDS = 900
RATE_LIMIT_PER_IP = 5
RATE_LIMIT_GLOBAL = 10

_ph = PasswordHasher()
# Used when username doesn't match so verification takes comparable Argon2 time.
_DUMMY_HASH = _ph.hash("planner-dummy-timing-shield-never-used")


def hash_password(password: str) -> str:
    return _ph.hash(password)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_credentials(settings: Settings, username: str, password: str, totp_code: str = "") -> bool:
    username_ok = hmac.compare_digest(username.strip(), settings.owner_username)
    target_hash = settings.owner_password_hash if username_ok else _DUMMY_HASH
    try:
        password_ok = _ph.verify(target_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        password_ok = False

    if not (username_ok and password_ok):
        return False

    if settings.owner_totp_secret:
        code = (totp_code or "").strip().replace(" ", "")
        if not code.isdigit() or len(code) != 6:
            return False
        totp = pyotp.TOTP(settings.owner_totp_secret)
        return bool(totp.verify(code, valid_window=1))
    return True


def client_ip(request: Request, settings: Settings) -> str:
    if settings.is_prod:
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip[:64]
    return (request.client.host if request.client else "unknown")[:64]


def check_cloudflare_access(request: Request, settings: Settings) -> None:
    if not settings.trust_cloudflare_access:
        return
    email = request.headers.get("cf-access-authenticated-user-email", "").strip().lower()
    if not email or not hmac.compare_digest(email, settings.cf_access_allowed_email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cloudflare Access identity mismatch.",
        )


def check_origin(request: Request, settings: Settings) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    origin_norm = origin.rstrip("/").lower()
    allowed = {settings.public_base_url.rstrip("/").lower()}
    if not settings.is_prod:
        host = request.headers.get("host", "").lower()
        if host:
            allowed.add(f"http://{host}")
            allowed.add(f"https://{host}")
    if origin_norm not in allowed:
        parsed = urlparse(origin_norm)
        host_only = request.headers.get("host", "").lower()
        if settings.is_prod or parsed.netloc != host_only:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request blocked.",
            )


def check_rate_limit(db: Database, ip: str) -> None:
    ip_fails, global_fails = db.count_recent_failures(ip, RATE_LIMIT_WINDOW_SECONDS)
    if ip_fails >= RATE_LIMIT_PER_IP or global_fails >= RATE_LIMIT_GLOBAL:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again in 15 minutes.",
            headers={"Retry-After": str(RATE_LIMIT_WINDOW_SECONDS)},
        )


def issue_session(
    response: Response,
    request: Request,
    db: Database,
    settings: Settings,
) -> dict[str, str]:
    raw_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(24)
    ttl = timedelta(hours=settings.session_ttl_hours)
    expires_at = (datetime.now(timezone.utc) + ttl).isoformat(timespec="seconds")
    db.create_session(
        token_hash=hash_token(raw_token),
        username=settings.owner_username,
        csrf_token=csrf_token,
        expires_at=expires_at,
        ip=client_ip(request, settings),
        user_agent=request.headers.get("user-agent", ""),
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
        max_age=int(ttl.total_seconds()),
    )
    return {"csrf_token": csrf_token, "expires_at": expires_at}


def clear_session(response: Response, request: Request, db: Database, settings: Settings) -> None:
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if raw_token:
        db.delete_session(hash_token(raw_token))
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
    )


def get_optional_session(request: Request, db: Database, settings: Settings) -> dict | None:
    check_cloudflare_access(request, settings)
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_token:
        return None
    return db.get_session(hash_token(raw_token))


def require_session(
    request: Request,
    db: Database,
    settings: Settings,
    *,
    require_csrf: bool = False,
) -> dict:
    session = get_optional_session(request, db, settings)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    if require_csrf:
        check_origin(request, settings)
        provided = request.headers.get(CSRF_HEADER_NAME, "")
        if not provided or not hmac.compare_digest(provided, session["csrf_token"]):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing CSRF token.",
            )
    return session


def _cli() -> None:
    """Interactive secret generator: python3 -m backend.auth"""
    print("=== planner credential & secret generator ===")
    pw = getpass.getpass("Enter owner password (hidden): ")
    if len(pw) < 10:
        raise SystemExit("Password must be at least 10 characters.")
    confirm = getpass.getpass("Confirm owner password: ")
    if pw != confirm:
        raise SystemExit("Passwords do not match.")

    pw_hash = hash_password(pw)
    secret_key = secrets.token_hex(32)
    ics_token = secrets.token_urlsafe(32)
    totp_secret = pyotp.random_base32()
    uri = pyotp.TOTP(totp_secret).provisioning_uri(name="owner", issuer_name="planner")

    print("\nCopy into .env (wrap OWNER_PASSWORD_HASH in single quotes so Compose doesn't expand $):\n")
    print(f"SECRET_KEY={secret_key}")
    print(f"OWNER_PASSWORD_HASH='{pw_hash}'")
    print(f"ICS_FEED_TOKEN={ics_token}")
    print(f"# Optional TOTP 2FA (leave blank to disable):")
    print(f"# OWNER_TOTP_SECRET={totp_secret}")
    print(f"# Authenticator URI: {uri}")


if __name__ == "__main__":
    _cli()

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Minimal .env loader for local runs; never overrides existing environment variables."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return int(raw)


@dataclass(frozen=True)
class Settings:
    env: str
    app_name: str
    public_base_url: str
    timezone_name: str
    timezone: ZoneInfo
    database_path: Path
    backup_dir: Path
    backup_keep: int
    secret_key: str
    owner_username: str
    owner_password_hash: str
    owner_totp_secret: str
    session_ttl_hours: int
    cookie_secure: bool
    trust_cloudflare_access: bool
    cf_access_allowed_email: str
    gemini_api_key: str
    gemini_model: str
    telegram_bot_token: str
    telegram_allowed_user_id: int | None
    daily_morning_hour: int
    daily_evening_hour: int
    ics_feed_token: str
    frontend_dir: Path

    @property
    def is_prod(self) -> bool:
        return self.env != "local"

    @property
    def ai_enabled(self) -> bool:
        return bool(self.gemini_api_key)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_allowed_user_id)

    @property
    def ics_enabled(self) -> bool:
        return len(self.ics_feed_token) >= 24


def load_settings(*, validate: bool = True) -> Settings:
    _load_dotenv()

    env = os.environ.get("ENV", "production").strip().lower() or "production"
    tz_name = os.environ.get("TIMEZONE", "Asia/Dubai").strip() or "Asia/Dubai"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid TIMEZONE: {tz_name!r}") from exc

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_uid_raw = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    tg_uid: int | None = None
    if tg_uid_raw:
        if not tg_uid_raw.isdigit() or int(tg_uid_raw) <= 0:
            raise ValueError("TELEGRAM_ALLOWED_USER_ID must be a positive integer.")
        tg_uid = int(tg_uid_raw)

    base_dir = Path(__file__).resolve().parent.parent
    settings = Settings(
        env=env,
        app_name=os.environ.get("APP_NAME", "planner").strip() or "planner",
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/"),
        timezone_name=tz_name,
        timezone=tz,
        database_path=Path(os.environ.get("DATABASE_PATH", str(base_dir / "data" / "planner.db"))),
        backup_dir=Path(os.environ.get("BACKUP_DIR", str(base_dir / "data" / "backups"))),
        backup_keep=max(1, _env_int("BACKUP_KEEP", 14)),
        secret_key=os.environ.get("SECRET_KEY", "").strip(),
        owner_username=os.environ.get("OWNER_USERNAME", "owner").strip() or "owner",
        owner_password_hash=os.environ.get("OWNER_PASSWORD_HASH", "").strip(),
        owner_totp_secret=os.environ.get("OWNER_TOTP_SECRET", "").strip().replace(" ", ""),
        session_ttl_hours=max(1, _env_int("SESSION_TTL_HOURS", 168)),
        cookie_secure=_env_bool("COOKIE_SECURE", default=(env != "local")),
        trust_cloudflare_access=_env_bool("TRUST_CLOUDFLARE_ACCESS", default=False),
        cf_access_allowed_email=os.environ.get("CF_ACCESS_ALLOWED_EMAIL", "").strip().lower(),
        gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
        gemini_model=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
        telegram_bot_token=tg_token,
        telegram_allowed_user_id=tg_uid,
        daily_morning_hour=min(23, max(0, _env_int("DAILY_MORNING_HOUR", 8))),
        daily_evening_hour=min(23, max(0, _env_int("DAILY_EVENING_HOUR", 21))),
        ics_feed_token=os.environ.get("ICS_FEED_TOKEN", "").strip(),
        frontend_dir=base_dir / "frontend",
    )

    if validate:
        validate_settings(settings)
    return settings


def validate_settings(settings: Settings) -> None:
    errors: list[str] = []
    if len(settings.secret_key) < 32 or settings.secret_key.startswith("replace-"):
        errors.append("SECRET_KEY must be set to at least 32 random characters.")
    if not settings.owner_password_hash.startswith("$argon2"):
        errors.append("OWNER_PASSWORD_HASH must be a valid Argon2 hash (run: python3 -m backend.auth).")
    if settings.telegram_bot_token and not settings.telegram_allowed_user_id:
        errors.append("TELEGRAM_ALLOWED_USER_ID is required whenever TELEGRAM_BOT_TOKEN is set.")
    if settings.ics_feed_token and len(settings.ics_feed_token) < 24:
        errors.append("ICS_FEED_TOKEN must be at least 24 characters long (or blank to disable).")
    if settings.trust_cloudflare_access and not settings.cf_access_allowed_email:
        errors.append("CF_ACCESS_ALLOWED_EMAIL is required when TRUST_CLOUDFLARE_ACCESS=true.")
    if errors:
        raise ValueError("Invalid configuration:\n- " + "\n- ".join(errors))

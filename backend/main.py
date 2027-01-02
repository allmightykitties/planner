from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.ai_capture import (
    CaptureError,
    CaptureTimeoutError,
    apply_capture_actions,
    parse_capture,
    undo_capture_on_state,
)
from backend.auth import (
    check_cloudflare_access,
    check_origin,
    check_rate_limit,
    clear_session,
    client_ip,
    get_optional_session,
    issue_session,
    require_session,
    verify_credentials,
)
from backend.bot import PlannerRuntime
from backend.config import Settings, load_settings
from backend.db import ConflictError, Database
from backend.fx import get_cached_rates_map, get_rates
from backend.ics_feed import build_ics_feed, verify_ics_token


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    totp_code: str = Field(default="", max_length=12)


class StateUpdateRequest(BaseModel):
    expected_version: int = Field(ge=1)
    state: dict


class CaptureParseRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1500)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings(validate=True)
    db = Database(cfg.database_path)
    runtime = PlannerRuntime(cfg, db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        db.init_db()
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(
        title=cfg.app_name,
        docs_url=None if cfg.is_prod else "/docs",
        redoc_url=None if cfg.is_prod else "/redoc",
        openapi_url=None if cfg.is_prod else "/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.runtime = runtime

    def get_db() -> Database:
        return db

    def get_cfg() -> Settings:
        return cfg

    def auth_read(request: Request, _db: Database = Depends(get_db), _cfg: Settings = Depends(get_cfg)) -> dict:
        return require_session(request, _db, _cfg, require_csrf=False)

    def auth_write(request: Request, _db: Database = Depends(get_db), _cfg: Settings = Depends(get_cfg)) -> dict:
        return require_session(request, _db, _cfg, require_csrf=True)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        if cfg.cookie_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.url.path.startswith(("/api/", "/cal/")):
            response.headers["Cache-Control"] = "private, no-store, max-age=0"
        return response

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/auth/me")
    async def auth_me(request: Request):
        session = get_optional_session(request, db, cfg)
        base = {
            "authenticated": bool(session),
            "totp_required": bool(cfg.owner_totp_secret),
            "app_name": cfg.app_name,
            "timezone": cfg.timezone_name,
            "features": {
                "ai": cfg.ai_enabled,
                "telegram": cfg.telegram_enabled,
                "ics": cfg.ics_enabled,
            },
        }
        if session:
            base["username"] = session["username"]
            base["csrf_token"] = session["csrf_token"]
        return base

    @app.post("/api/auth/login")
    async def login(payload: LoginRequest, request: Request, response: Response):
        check_cloudflare_access(request, cfg)
        check_origin(request, cfg)
        ip = client_ip(request, cfg)
        check_rate_limit(db, ip)

        ok = verify_credentials(cfg, payload.username, payload.password, payload.totp_code)
        db.record_login_attempt(ip, ok)
        if not ok:
            db.log_audit("auth", "login_failed", ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials or authenticator code.",
            )
        issued = issue_session(response, request, db, cfg)
        db.log_audit(cfg.owner_username, "login_success", ip)
        return {
            "authenticated": True,
            "username": cfg.owner_username,
            "csrf_token": issued["csrf_token"],
            "expires_at": issued["expires_at"],
        }

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response, _session: dict = Depends(auth_write)):
        clear_session(response, request, db, cfg)
        db.log_audit(cfg.owner_username, "logout", "")
        return {"authenticated": False}

    @app.get("/api/rates")
    async def fx_rates(refresh: bool = False, _session: dict = Depends(auth_read)):
        return await asyncio.to_thread(get_rates, db, refresh)

    @app.get("/api/state")
    async def get_state(_session: dict = Depends(auth_read)):
        snapshot = db.get_state()
        snapshot["captures"] = db.list_captures(limit=15)
        return snapshot

    @app.put("/api/state")
    async def put_state(payload: StateUpdateRequest, _session: dict = Depends(auth_write)):
        try:
            return db.save_state(payload.state, payload.expected_version)
        except ConflictError as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": str(exc),
                    "version": exc.version,
                    "updated_at": exc.updated_at,
                    "state": exc.state,
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    @app.post("/api/capture/parse")
    async def capture_parse(payload: CaptureParseRequest, _session: dict = Depends(auth_write)):
        if not cfg.ai_enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Gemini Magic Capture is not configured (missing GEMINI_API_KEY).",
            )
        state = db.get_state()["state"]
        now_local = datetime.now(cfg.timezone)
        try:
            plan = await parse_capture(cfg, payload.text, state, now_local)
        except CaptureTimeoutError as exc:
            raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc)) from exc
        except CaptureError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
        cap_id = f"cap-{secrets.token_hex(6)}"
        record = db.create_capture(cap_id, "web", payload.text, plan.summary, plan.model_dump())
        return record

    @app.post("/api/capture/{capture_id}/confirm")
    async def capture_confirm(capture_id: str, _session: dict = Depends(auth_write)):
        entry = db.get_capture(capture_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Capture not found.")
        if not db.mark_capture_status(capture_id, "applying", expected_status="pending"):
            raise HTTPException(status_code=409, detail=f"Capture is already {entry['status']}.")
        now_local = datetime.now(cfg.timezone)
        actions = entry["plan"].get("actions", [])
        try:
            rates = get_cached_rates_map(db)
            res, meta = db.mutate_state(lambda s, _v: apply_capture_actions(s, actions, now_local, rates))
        except ValueError as exc:
            db.mark_capture_status(capture_id, "pending", expected_status="applying")
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        db.mark_capture_applied(capture_id, res["prev_state"], res["version"], meta)
        db.log_audit(cfg.owner_username, "capture_confirm", capture_id)
        return {
            "capture_id": capture_id,
            "summary": meta["summary"],
            "version": res["version"],
            "updated_at": res["updated_at"],
            "state": res["state"],
        }

    @app.post("/api/capture/{capture_id}/cancel")
    async def capture_cancel(capture_id: str, _session: dict = Depends(auth_write)):
        ok = db.mark_capture_status(capture_id, "cancelled", expected_status="pending")
        if not ok:
            raise HTTPException(status_code=404, detail="Pending capture not found.")
        return {"capture_id": capture_id, "status": "cancelled"}

    @app.post("/api/capture/{capture_id}/undo")
    async def capture_undo(capture_id: str, _session: dict = Depends(auth_write)):
        entry = db.get_capture(capture_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Capture not found.")
        if not db.mark_capture_status(capture_id, "undoing", expected_status="applied"):
            raise HTTPException(status_code=409, detail=f"Capture cannot be undone (status: {entry['status']}).")
        rates = get_cached_rates_map(db)
        res, _ = db.mutate_state(lambda s, ver: (undo_capture_on_state(s, ver, entry, rates), None))
        db.mark_capture_status(capture_id, "undone", expected_status="undoing")
        db.log_audit(cfg.owner_username, "capture_undo", capture_id)
        return {
            "capture_id": capture_id,
            "version": res["version"],
            "updated_at": res["updated_at"],
            "state": res["state"],
        }

    @app.get("/api/capture/history")
    async def capture_history(_session: dict = Depends(auth_read)):
        return {"captures": db.list_captures(limit=20)}

    @app.get("/api/export")
    async def export_json(_session: dict = Depends(auth_read)):
        snapshot = db.get_state()
        stamp = datetime.now(cfg.timezone).strftime("%Y%m%d-%H%M%S")
        body = json.dumps(snapshot, indent=2, ensure_ascii=False)
        return Response(
            content=body,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="planner-export-{stamp}.json"'},
        )

    @app.post("/api/backup")
    async def create_backup(_session: dict = Depends(auth_write)):
        dest = db.create_backup(cfg.backup_dir, cfg.backup_keep)
        db.log_audit(cfg.owner_username, "backup", dest.name)
        return {"backup": dest.name}

    @app.get("/api/ics-info")
    async def ics_info(_session: dict = Depends(auth_read)):
        if not cfg.ics_enabled:
            return {"enabled": False, "url": None}
        return {"enabled": True, "url": f"{cfg.public_base_url}/cal/{cfg.ics_feed_token}.ics"}

    @app.get("/cal/{token}.ics")
    async def ics_calendar(token: str):
        if not verify_ics_token(token, cfg):
            raise HTTPException(status_code=404, detail="Not found.")
        state = db.get_state()["state"]
        payload = build_ics_feed(state, cfg)
        return Response(
            content=payload,
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": 'inline; filename="planner.ics"'},
        )

    # --- Static PWA files ---
    icons_dir = cfg.frontend_dir / "icons"
    if icons_dir.is_dir():
        app.mount("/icons", StaticFiles(directory=str(icons_dir)), name="icons")

    @app.get("/manifest.json")
    async def manifest():
        return FileResponse(
            cfg.frontend_dir / "manifest.json",
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/sw.js")
    async def service_worker():
        return FileResponse(
            cfg.frontend_dir / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/")
    async def index():
        return FileResponse(
            cfg.frontend_dir / "index.html",
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    return app


# Uvicorn entry point: `uvicorn backend.main:create_app --factory`


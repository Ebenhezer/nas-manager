from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app import __version__
from app.api.v1.auth import clear_auth_cookies, set_auth_cookies
from app.api.v1.deps import CurrentUser
from app.core.errors import UnauthorizedError
from app.db.dependencies import get_db
from app.services import auth_service
from app.services.security import effective_permissions_for_user

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
templates = Jinja2Templates(directory=WEB_DIR / "templates")

router = APIRouter(include_in_schema=False)


def resolve_web_user(request: Request, db: Session = Depends(get_db)) -> CurrentUser | None:
    """Return the current user for web pages, or ``None`` when anonymous."""
    settings = request.app.state.settings
    raw_token = request.cookies.get(settings.session_cookie_name)
    loaded = auth_service.load_valid_session(db, raw_token, settings)
    if loaded is None:
        return None
    row, user = loaded
    return CurrentUser(user=user, session=row, permissions=effective_permissions_for_user(db, user))


def _page_context(request: Request, current: CurrentUser | None) -> dict[str, object]:
    settings = request.app.state.settings
    # The middleware puts a fresh token on request.state for first-time
    # visitors (before the Set-Cookie response exists); afterwards the browser
    # cookie is authoritative.
    csrf = (
        request.cookies.get(settings.csrf_cookie_name, "")
        or getattr(request.state, "csrf_token", "")
        or ""
    )
    perms = frozenset(current.permissions) if current else frozenset()
    return {
        "app_name": settings.app_name,
        "version": __version__,
        "csrf_token": csrf,
        "user": current.user if current else None,
        "permissions": perms,
        "can": lambda perm: perm in perms,
    }


def _protected(current: CurrentUser | None) -> RedirectResponse | None:
    if current is None:
        return RedirectResponse("/login", status_code=302)
    return None


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    if current is not None:
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request, "login.html", _page_context(request, None))


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(min_length=1, max_length=64),
    password: str = Form(min_length=1, max_length=512),
    db: Session = Depends(get_db),
) -> Response:
    settings = request.app.state.settings
    client = request.client
    result = auth_service.authenticate(
        db,
        username=username,
        password=password,
        ip_address=client.host if client is not None else None,
        user_agent=request.headers.get("user-agent"),
        settings=settings,
        throttle=request.app.state.throttle,
    )
    if result.ok and result.user is not None and result.raw_session_token is not None:
        response = RedirectResponse("/", status_code=303)
        set_auth_cookies(response, settings, result.raw_session_token, result.csrf_token or "")
        return response
    ctx = _page_context(request, None)
    ctx["error"] = result.error_message or "Invalid username or password"
    return templates.TemplateResponse(request, "login.html", ctx, status_code=401)


@router.post("/logout")
def logout_submit(
    request: Request,
    current: CurrentUser | None = Depends(resolve_web_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if current is not None and current.session is not None:
        auth_service.logout(db, current.session, actor=current.user)
    response = RedirectResponse("/login", status_code=303)
    clear_auth_cookies(response, request.app.state.settings)
    return response


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(request, "dashboard.html", _page_context(request, current))


@router.get("/users", response_class=HTMLResponse)
def users_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "users:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: users:read")
    return templates.TemplateResponse(request, "users.html", _page_context(request, current))


@router.get("/groups", response_class=HTMLResponse)
def groups_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "groups:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: groups:read")
    return templates.TemplateResponse(request, "groups.html", _page_context(request, current))


@router.get("/audit", response_class=HTMLResponse)
def audit_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "audit:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: audit:read")
    return templates.TemplateResponse(request, "audit.html", _page_context(request, current))


@router.get("/logging", response_class=HTMLResponse)
def logging_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "system:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: system:read")
    return templates.TemplateResponse(request, "logging.html", _page_context(request, current))


@router.get("/files", response_class=HTMLResponse)
def files_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    # NAS folders need files:read; USB drives (Phase 16) need removable:read;
    # the public share folder (Phase 17) needs public_share:read; folders
    # shared with the user (Phase 23) need files:shared.
    readable = {"files:read", "removable:read", "public_share:read", "files:shared"}
    if current is None or not (readable & set(current.permissions)):
        raise UnauthorizedError(
            "Missing required permission: files:read, removable:read, public_share:read"
            " or files:shared"
        )
    return templates.TemplateResponse(request, "files.html", _page_context(request, current))


@router.get("/samba", response_class=HTMLResponse)
def samba_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "samba:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: samba:read")
    return templates.TemplateResponse(request, "samba.html", _page_context(request, current))


@router.get("/disks", response_class=HTMLResponse)
def disks_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "disks:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: disks:read")
    return templates.TemplateResponse(request, "disks.html", _page_context(request, current))


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "settings:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: settings:read")
    return templates.TemplateResponse(request, "settings.html", _page_context(request, current))


@router.get("/public/upload", response_class=HTMLResponse)
def public_upload_page(request: Request) -> Response:
    """The public drop page: upload-only, no authentication, no listing."""
    return templates.TemplateResponse(request, "public_upload.html", _page_context(request, None))


@router.get("/public", response_class=HTMLResponse)
def public_share_page(request: Request) -> Response:
    """The public share (Phase 17): browse and download, no authentication.

    The page itself always renders; the API behind it answers 404 while
    sharing is off and the page says so. ``?path=`` deep-links a folder."""
    return templates.TemplateResponse(request, "public_share.html", _page_context(request, None))


@router.get("/uploads", response_class=HTMLResponse)
def uploads_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "uploads:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: uploads:read")
    return templates.TemplateResponse(request, "uploads.html", _page_context(request, current))


@router.get("/tokens", response_class=HTMLResponse)
def api_tokens_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "api_tokens:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: api_tokens:read")
    return templates.TemplateResponse(request, "api_tokens.html", _page_context(request, current))


@router.get("/remote-sync", response_class=HTMLResponse)
def remote_sync_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "remotes:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: remotes:read")
    return templates.TemplateResponse(request, "remote_sync.html", _page_context(request, current))


@router.get("/monitoring", response_class=HTMLResponse)
def monitoring_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "system:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: system:read")
    return templates.TemplateResponse(request, "monitoring.html", _page_context(request, current))


@router.get("/alerts", response_class=HTMLResponse)
def alerts_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "system:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: system:read")
    return templates.TemplateResponse(request, "alerts.html", _page_context(request, current))


@router.get("/config", response_class=HTMLResponse)
def config_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or not {"config:export", "config:import"} & current.permissions:
        raise UnauthorizedError("Missing required permission: config:export or config:import")
    return templates.TemplateResponse(request, "config.html", _page_context(request, current))


@router.get("/backups", response_class=HTMLResponse)
def backups_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "backup:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: backup:read")
    return templates.TemplateResponse(request, "backups.html", _page_context(request, current))


def _gallery(request: Request, current: CurrentUser | None, title: str, kind: str) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    if current is None or "media:read" not in current.permissions:
        raise UnauthorizedError("Missing required permission: media:read")
    context = _page_context(request, current) | {"page_title": title, "default_kind": kind}
    return templates.TemplateResponse(request, "gallery.html", context)


@router.get("/gallery", response_class=HTMLResponse)
def gallery_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    return _gallery(request, current, "Gallery", "")


@router.get("/videos", response_class=HTMLResponse)
def videos_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    return _gallery(request, current, "Videos", "video")


@router.get("/profile", response_class=HTMLResponse)
def profile_page(
    request: Request, current: CurrentUser | None = Depends(resolve_web_user)
) -> Response:
    redirect = _protected(current)
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(request, "profile.html", _page_context(request, current))

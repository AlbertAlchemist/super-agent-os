"""单账号登录（规格 00：单机单组织，登录只要一个本地账号）。

只用标准库做签名 cookie，不引入规格没写的依赖。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse

from app.config import Settings, get_settings

COOKIE_NAME = "agentos_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
LOCAL_USER = "local"


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: bytes, secret: str) -> str:
    return _b64e(hmac.new(secret.encode(), payload, hashlib.sha256).digest())


def issue_session(settings: Settings, subject: str = LOCAL_USER) -> str:
    payload = json.dumps({"sub": subject, "exp": int(time.time()) + SESSION_TTL_SECONDS}).encode()
    return f"{_b64e(payload)}.{_sign(payload, settings.session_secret)}"


def read_session(token: str | None, settings: Settings) -> str | None:
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    try:
        payload = _b64d(body)
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(payload, settings.session_secret)):
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if int(data.get("exp", 0)) < time.time():
        return None
    return str(data.get("sub") or LOCAL_USER)


def check_password(password: str, settings: Settings) -> bool:
    if not settings.admin_password:
        return False
    return hmac.compare_digest(password, settings.admin_password)


def current_user(request: Request, settings: Settings = Depends(get_settings)) -> str | None:
    return read_session(request.cookies.get(COOKIE_NAME), settings)


def require_admin_page(request: Request, settings: Settings = Depends(get_settings)) -> str:
    """页面用：未登录跳登录页。"""
    user = read_session(request.cookies.get(COOKIE_NAME), settings)
    if not user:
        target = request.url.path
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": f"/admin/login?next={target}"},
        )
    return user


def require_admin_api(request: Request, settings: Settings = Depends(get_settings)) -> str:
    """API 用：未登录返回 401 JSON。"""
    user = read_session(request.cookies.get(COOKIE_NAME), settings)
    if not user:
        raise HTTPException(status_code=401, detail="Admin login required.")
    return user


def redirect_to_login(path: str = "/admin/tools") -> RedirectResponse:
    return RedirectResponse(url=f"/admin/login?next={path}", status_code=303)

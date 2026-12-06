"""知乎 OAuth 登录（openapi.zhihu.com）。与内容 API（developer.zhihu.com + Access Secret）独立。
授权码流程：authorize → 回调 authorization_code → access_token → /user。
凭证 App ID/Key 由赛事页面创建项目后领取；state 自管防 CSRF。
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from urllib.parse import urlencode

import httpx

from .config import settings

OAUTH_BASE = "https://openapi.zhihu.com"
_states: dict = {}
_lock = threading.Lock()


def configured() -> bool:
    return bool(settings.ZHIHU_APP_ID and settings.ZHIHU_APP_KEY and settings.ZHIHU_OAUTH_REDIRECT_URI)


def new_state(ttl: int = 600) -> str:
    st = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        for k in [k for k, e in _states.items() if e <= now]:
            _states.pop(k, None)
        _states[st] = now + ttl
    return st


def consume_state(state: str) -> bool:
    if not state:
        return False
    with _lock:
        exp = _states.pop(state, None)
    return bool(exp and exp > time.time())


def authorize_url(state: str) -> str:
    params = {"redirect_uri": settings.ZHIHU_OAUTH_REDIRECT_URI, "app_id": settings.ZHIHU_APP_ID, "response_type": "code", "state": state}
    return f"{OAUTH_BASE}/authorize?" + urlencode(params)


def _redact(t: str) -> str:
    if settings.ZHIHU_APP_KEY:
        t = t.replace(settings.ZHIHU_APP_KEY, "***")
    return re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.]+", r"\1***", t)


def exchange_token(code: str) -> dict:
    form = {"app_id": settings.ZHIHU_APP_ID, "app_key": settings.ZHIHU_APP_KEY,
            "grant_type": "authorization_code", "redirect_uri": settings.ZHIHU_OAUTH_REDIRECT_URI, "code": code}
    try:
        with httpx.Client(timeout=20) as c:
            resp = c.post(f"{OAUTH_BASE}/access_token", data=form, headers={"Accept": "application/json"})
        body = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise RuntimeError(_redact(f"换取 token 失败: {e}"))
    inner = body.get("data") if isinstance(body.get("data"), dict) else {}
    token = str(body.get("access_token") or inner.get("access_token") or "").strip()
    code_ok = str(body.get("code", body.get("Code", ""))) == "20000"
    if not token and not code_ok:
        raise RuntimeError(_redact(f"换取 token 失败: {body.get('message', body)}"))
    return {"access_token": token, **inner}


def get_user(token: str) -> dict:
    try:
        with httpx.Client(timeout=20) as c:
            resp = c.get(f"{OAUTH_BASE}/user", headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        body = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise RuntimeError(_redact(f"获取用户失败: {e}"))
    bc = str(body.get("code", body.get("Code", "")))
    if bc and bc not in ("20000", "0"):
        raise RuntimeError(_redact(f"获取用户失败: {body.get('message', body)}"))
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    uid = data.get("uid")
    if uid is None:
        raise RuntimeError("响应缺少 uid")
    # uid int64 无损转字符串
    return {"uid": str(uid), "name": data.get("fullname") or data.get("name") or f"知乎用户{str(uid)[-4:]}",
            "avatar": data.get("avatar_path", "")}
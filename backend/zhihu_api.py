"""知乎开放平台 HTTP API 客户端（真实内容源 + 知识库 RAG + 直答）。

依据官方 Skill references/http-api.md。鉴权：
    Authorization: Bearer <access_secret>
    X-Request-Timestamp: <秒级 Unix 时间戳>
    Content-Type: application/json

凭证 = Access Secret（https://developer.zhihu.com/profile 生成），环境变量 ZHIHU_ACCESS_SECRET。
安全：Access Secret 只发往 developer.zhihu.com（host 钉死）；异常/日志脱敏；不入仓库/前端。
治理：TTL 缓存 + 请求去重；幂等 GET 网络/90001 有限重试；20001/30001/10001 不重试。
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Optional
from urllib.parse import urlparse

import httpx

DEFAULT_BASE = "https://developer.zhihu.com"
_ALLOWED_HOST = "developer.zhihu.com"


class ZhihuError(RuntimeError):
    code = 0


class ZhihuNotConfigured(ZhihuError):
    code = 20001


class ZhihuAuthError(ZhihuError):
    code = 20001


class ZhihuRateLimitError(ZhihuError):
    code = 30001


class ZhihuParamError(ZhihuError):
    code = 10001


class ZhihuUpstreamError(ZhihuError):
    code = 90001


_ERR = {
    10001: "参数错误",
    20001: "鉴权失败（Access Secret 无效或过期，请在 developer.zhihu.com/profile 重新生成）",
    30001: "触发频率限制或当日额度耗尽（停止重试，可查询 quota；自然日重置）",
    90001: "知乎服务端内部错误",
    40004: "知识库不存在",
    50002: "知识库检索失败",
}


def access_secret() -> str:
    return os.getenv("ZHIHU_ACCESS_SECRET", "").strip()


def configured() -> bool:
    return bool(access_secret())


def _base() -> str:
    base = os.getenv("ZHIHU_API_BASE", DEFAULT_BASE).strip().rstrip("/")
    try:
        p = urlparse(base)
        port = p.port
    except ValueError:
        raise ZhihuError("ZHIHU_API_BASE 非法，已拒绝以保护凭证")
    # 强制 canonical HTTPS + 官方主机 + 标准端口，堵 http 明文泄露 Bearer Access Secret / userinfo 绕过
    if p.scheme != "https" or (p.hostname or "") != _ALLOWED_HOST or port not in (None, 443) or p.username or p.password:
        raise ZhihuError(f"ZHIHU_API_BASE 必须为 https://{_ALLOWED_HOST}，已拒绝以保护凭证")
    return base


def _redact(text: str) -> str:
    sec = access_secret()
    if sec:
        text = text.replace(sec, "***")
    return re.sub(r"Bearer\s+[A-Za-z0-9_\-\.]+", "Bearer ***", text)


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {access_secret()}",
        "X-Request-Timestamp": str(int(time.time())),
        "Content-Type": "application/json",
    }


# ---------------- TTL 缓存 + 去重 ----------------
_cache: dict = {}
_lock = threading.Lock()


def _cache_get(key: str):
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
        _cache.pop(key, None)
    return None


_CACHE_MAX = 2000


def _cache_set(key: str, val, ttl: float):
    with _lock:
        now = time.time()
        if len(_cache) >= _CACHE_MAX:      # 有界化：先清过期，仍超限则淘汰最早到期的，防长跑内存泄漏
            for k in [k for k, v in _cache.items() if v[0] <= now]:
                _cache.pop(k, None)
            if len(_cache) >= _CACHE_MAX:
                for k in sorted(_cache, key=lambda x: _cache[x][0])[:len(_cache) - _CACHE_MAX + 1]:
                    _cache.pop(k, None)
        _cache[key] = (now + ttl, val)


def _ttl() -> float:
    try:
        v = float(os.getenv("ZHIHU_CACHE_TTL", "600"))
        return v if v >= 0 else 600.0
    except (TypeError, ValueError):
        return 600.0


def _timeout() -> float:
    try:
        v = float(os.getenv("ZHIHU_TIMEOUT", "20"))
        return v if v > 0 else 20.0
    except (TypeError, ValueError):
        return 20.0


def _request(method: str, path: str, *, params: dict = None, json_body: dict = None,
             retry: bool = True, timeout: float = None, cache_ttl: float = None) -> dict:
    if not configured():
        raise ZhihuNotConfigured("未配置 ZHIHU_ACCESS_SECRET")
    timeout = timeout or _timeout()
    params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    cache_key = f"{method}:{path}:{sorted(params.items())}:{json_body}"
    if method == "GET" and cache_ttl:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    url = f"{_base()}{path}"
    attempts = 3 if retry else 1
    last_err = None
    for i in range(attempts):
        try:
            with httpx.Client(timeout=timeout) as client:
                if method == "GET":
                    resp = client.get(url, headers=_headers(), params=params)
                else:
                    resp = client.post(url, headers=_headers(), json=json_body)
                resp.raise_for_status()
                body = resp.json()
            break
        except httpx.HTTPStatusError as e:
            raise ZhihuUpstreamError(_redact(f"HTTP {e.response.status_code}: {e.response.text[:200]}")) from e
        except httpx.HTTPError as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(0.5 * (2 ** i))
                continue
            raise ZhihuUpstreamError(_redact(f"网络请求失败: {e}")) from e
    else:
        raise ZhihuUpstreamError(_redact(f"网络请求失败: {last_err}"))

    code = int(body.get("Code", 0))
    if code != 0:
        msg = _ERR.get(code, body.get("Message", "未知错误"))
        cls = {10001: ZhihuParamError, 20001: ZhihuAuthError, 30001: ZhihuRateLimitError}.get(code, ZhihuUpstreamError)
        raise cls(_redact(msg))
    data = body.get("Data", {}) or {}
    if method == "GET" and cache_ttl:
        _cache_set(cache_key, data, cache_ttl)
    return data


# ---------------- 内容接口 ----------------

def zhihu_search(query: str, count: int = 10) -> list[dict]:
    count = max(1, min(10, count))
    data = _request("GET", "/api/v1/content/zhihu_search",
                    params={"Query": query, "Count": count}, cache_ttl=_ttl())
    return data.get("Items", []) or []


def hot_list(limit: int = 30) -> list[dict]:
    limit = max(1, min(30, limit))
    data = _request("GET", "/api/v1/content/hot_list", params={"Limit": limit}, cache_ttl=_ttl())
    return data.get("Items", []) or []


def question_answers(question_url: str, offset: int = 0, limit: int = 20) -> dict:
    limit = max(1, min(50, limit))
    data = _request("GET", "/api/v1/content/question_answers",
                    params={"QuestionUrl": question_url, "Offset": max(0, offset), "Limit": limit},
                    cache_ttl=_ttl())
    return {"Items": data.get("Items", []) or [], "Paging": data.get("Paging", {}) or {}}


def question_answers_all(question_url: str, max_pages: int = 2, limit: int = 50) -> tuple[list[dict], bool]:
    """按官方分页语义翻页：IsEnd 判终、NextOffset 严格 Int64、短页不判终、缺失即停。
    返回 (items, paging_incomplete)。"""
    items: list[dict] = []
    offset = 0
    incomplete = False
    for _ in range(max(1, max_pages)):
        page = question_answers(question_url, offset=offset, limit=limit)
        items.extend(page["Items"])
        paging = page["Paging"]
        if paging.get("IsEnd", True):
            break
        nxt = paging.get("NextOffset")
        if nxt is None:
            incomplete = True
            break
        try:
            offset = int(nxt)
        except (TypeError, ValueError):
            incomplete = True
            break
    else:
        incomplete = True  # 翻页预算耗尽但仍未到 IsEnd → 截断，如实标注
    return items, incomplete


def question_recommendations(query: Optional[str] = None, count: int = 5) -> list[dict]:
    count = max(1, min(20, count))
    params = {"Count": count}
    if query and query.strip():
        params["Query"] = query.strip()
    data = _request("GET", "/api/v1/user/question_recommendations", params=params, cache_ttl=_ttl())
    return data.get("Items", []) or []


def quota(api_ids: Optional[str] = None) -> list[dict]:
    data = _request("GET", "/api/v1/quota", params={"APIIDs": api_ids} if api_ids else {}, cache_ttl=60)
    return data if isinstance(data, list) else (data.get("Items", []) or [])


# ---------------- 知识库 RAG ----------------

def knowledge_bases(scope: str = "all") -> list[dict]:
    data = _request("GET", "/api/v1/knowledge/bases", params={"Scope": scope}, cache_ttl=_ttl())
    return data.get("Items", []) or []


def knowledge_search(query: str, base_ids: Optional[list] = None, scopes: Optional[list] = None,
                     limit: int = 10) -> list[str]:
    body = {"Query": query, "Limit": max(1, min(10, limit))}
    if base_ids:
        body["KnowledgeBaseIDs"] = [str(b) for b in base_ids]
    if scopes:
        body["RecallScopes"] = scopes
    if not base_ids and not scopes:
        body["RecallScopes"] = ["personal"]
    data = _request("POST", "/api/v1/knowledge/search", json_body=body, retry=False)
    content = data.get("Content", [])
    return content if isinstance(content, list) else []


# ---------------- 直答（可选辅助） ----------------

def zhida(query: str, model: str = "zhida-thinking-1p5", timeout: float = 60) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": query}], "stream": False}
    if not configured():
        raise ZhihuNotConfigured("未配置 ZHIHU_ACCESS_SECRET")
    url = f"{_base()}/v1/chat/completions"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=_headers(), json=body)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as e:
        raise ZhihuUpstreamError(_redact(f"直答调用失败: {e}")) from e
    if "error" in data:
        raise ZhihuUpstreamError(_redact(str(data["error"])))
    msg = (data.get("choices") or [{}])[0].get("message", {})
    return {"content": msg.get("content", ""), "reasoning": msg.get("reasoning_content", "")}
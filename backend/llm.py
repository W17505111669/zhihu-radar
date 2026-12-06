"""可插拔的大模型客户端（OpenAI 兼容 Chat Completions）。

支持任意 OpenAI 兼容端点：DeepSeek / 通义千问(compatible-mode) / 智谱 GLM /
Kimi(Moonshot) / OpenAI 等，只需在 .env 配置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL。

未配置 Key 时 enabled=False，上层自动切换到离线演示模式，保证 Demo 永远可运行。
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# 对外统一文案：上游响应体可能夹带密钥掩码片段（sk-abc***xyz）、request id、内部网关信息，
# 一律只进 logger，绝不经 LLMError → HTTP detail 回吐给 API 调用方。
_UNAVAILABLE = "AI 服务暂不可用，请稍后重试"

# sk- 开头的 key 片段（含厂商回显的掩码形态）、Bearer 头、常见凭证字段、请求/追踪 ID
_KEY_RE = re.compile(r"(?i)sk-[A-Za-z0-9_*\-]+")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.=]+")
_CRED_FIELD_RE = re.compile(
    r"""(?i)(["']?(?:api[_-]?key|apikey|access[_-]?token|authorization|secret)["']?\s*[:=]\s*["']?)"""
    r"""([^\s"',;}]{4,})""")
_REQ_ID_RE = re.compile(
    r"""(?i)(["']?(?:request[\s_-]?id|requestid|x-request-id|trace[\s_-]?id|traceid)["']?\s*[:=]\s*["']?)"""
    r"""([A-Za-z0-9_\-\.]{4,})""")


def _redact(text, *extra_secrets: str) -> str:
    """抹掉密钥片段 / Bearer / 凭证字段 / request id（复用 zhihu_api._redact 思路）。"""
    t = str(text) if text is not None else ""
    for sec in extra_secrets:
        if sec:
            t = t.replace(sec, "***")
    t = _KEY_RE.sub("sk-***", t)
    t = _BEARER_RE.sub(r"\1***", t)
    t = _CRED_FIELD_RE.sub(r"\1***", t)
    t = _REQ_ID_RE.sub(r"\1***", t)
    return t


def _body_text(resp) -> str:
    """尽力取上游响应体原文（只用于日志），任何异常都不让错误路径二次崩溃。"""
    try:
        return resp.text or ""
    except Exception:      # noqa: BLE001  解码/流式读取失败不应掩盖真正的上游错误
        return ""


def _vendor_code(resp) -> str:
    """只提取厂商结构化 error.code / code：脱敏 + 字符白名单 + 截断，不携带任何原文。"""
    try:
        body = resp.json()
    except Exception:      # noqa: BLE001  非 JSON / 空体都属正常降级
        return ""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    code = ""
    if isinstance(err, dict):
        code = err.get("code") or err.get("type") or ""
    elif isinstance(err, str):
        code = err
    if not code:
        code = body.get("code") or ""
    return re.sub(r"[^0-9A-Za-z_.\-]", "", _redact(code))[:40]


def _safe_float(v, default: float) -> float:
    try:
        f = float(v)
        return f if f > 0 else default
    except (TypeError, ValueError):
        return default


@dataclass
class LLMConfig:
    api_key: str = ""
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-chat"
    timeout: float = 120.0

    @classmethod
    def from_env(cls) -> "LLMConfig":
        return cls(
            api_key=os.getenv("LLM_API_KEY", "").strip(),
            base_url=os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").strip().rstrip("/"),
            model=os.getenv("LLM_MODEL", "deepseek-chat").strip(),
            timeout=_safe_float(os.getenv("LLM_TIMEOUT"), 120.0),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)


class LLMError(RuntimeError):
    pass


def _extract_json(text: str) -> dict:
    """从模型输出里稳健地抠出 JSON 对象。"""
    if not isinstance(text, str):
        raise LLMError("模型未返回可解析的 JSON")
    text = text.strip()
    # 去掉 ```json ... ``` 围栏
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    # 直接尝试
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 退化：逐个 '{' 用 raw_decode 做平衡扫描，取第一个可解析的 JSON 对象
    # （模型在 JSON 前后夹带含 {} 的中文说明时，首{尾}切片会失败，这里不会）
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise LLMError("模型未返回可解析的 JSON")


def chat_json(system: str, user: str, cfg: LLMConfig, *, temperature: float = 0.4) -> dict:
    """调用大模型并返回解析后的 JSON dict。失败抛 LLMError。"""
    if not cfg.enabled:
        raise LLMError("未配置 LLM_API_KEY")

    url = f"{cfg.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        # 多数 OpenAI 兼容端点支持 JSON 模式；不支持时下面的解析兜底也能工作
        "response_format": {"type": "json_object"},
    }

    resp = None
    try:
        with httpx.Client(timeout=cfg.timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
            if resp.status_code == 400 and "response_format" in resp.text:
                # 某些端点不支持 response_format，去掉重试
                payload.pop("response_format", None)
                resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as e:
        # 完整原文只进日志；对外只留状态码 + 厂商 error.code，杜绝密钥片段 / request id 外泄
        logger.warning("LLM 上游返回 HTTP %s（model=%s）原文: %s",
                       e.response.status_code, cfg.model, _body_text(e.response))
        code = _vendor_code(e.response)
        raise LLMError(f"{_UNAVAILABLE}（HTTP {e.response.status_code}"
                       + (f", code={code}" if code else "") + "）") from e
    except httpx.HTTPError as e:
        logger.warning("LLM 网络异常（model=%s）: %s", cfg.model, _redact(e, cfg.api_key))
        raise LLMError(f"{_UNAVAILABLE}（网络异常 {type(e).__name__}）") from e
    except ValueError as e:
        logger.warning("LLM 响应非合法 JSON（model=%s）原文: %s", cfg.model, _body_text(resp))
        raise LLMError(f"{_UNAVAILABLE}（响应不是合法 JSON）") from e

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        logger.warning("LLM 响应结构异常（model=%s）原文: %s", cfg.model, json.dumps(data, ensure_ascii=False, default=str))
        raise LLMError(f"{_UNAVAILABLE}（响应结构异常）") from e

    return _extract_json(content)
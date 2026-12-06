"""舆情雷达 SaaS · 应用入口。分层架构 + 中间件 + OpenAPI + 静态前端。

运行：python -m uvicorn backend.saas.main:app --reload
"""
from __future__ import annotations

import os
import time
import logging
import threading
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .database import init_db, SessionLocal
from .routers import api
from .. import zhihu_api

_log = logging.getLogger(__name__)

app = FastAPI(title=settings.APP_NAME, version=settings.VERSION,
              description="企业级知乎口碑/舆情监控 SaaS · 多租户 · 订阅计费 · AI 情感/风险/竞品分析")
app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])

# 轻量 per-IP 限流（读/写分桶；仅采信可信反代的 XFF）
_hits: dict = {}
_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    """直连对端 IP；只有当它确实是配置过的可信反代时，才采信 X-Forwarded-For。
    否则攻击者每次随机伪造 XFF 即可 100% 绕过限流并撑爆内存字典。"""
    peer = request.client.host if request.client else "?"
    xff = request.headers.get("x-forwarded-for")
    if xff and peer in settings.TRUSTED_PROXIES:
        return xff.split(",")[0].strip()
    return peer


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        ip = _client_ip(request)
        write = request.method not in ("GET", "HEAD", "OPTIONS")
        limit = settings.RATE_LIMIT_PER_MIN if write else settings.RATE_LIMIT_PER_MIN * 5
        now = time.time()
        with _lock:
            if len(_hits) > 5000:   # 防无界内存增长
                for k in [k for k, v in _hits.items() if not any(now - t < 60 for t in v)]:
                    _hits.pop(k, None)
            key = (ip, "w" if write else "r")
            h = [t for t in _hits.get(key, []) if now - t < 60]
            if len(h) >= limit:
                return JSONResponse({"detail": "请求过于频繁"}, status_code=429)
            h.append(now); _hits[key] = h
    return await call_next(request)


app.include_router(api)
init_db()  # 幂等建表（import 即就绪，不依赖 startup 事件）


@app.get("/api/health")
def health():
    return {"status": "ok", "app": settings.APP_NAME, "version": settings.VERSION,
            "llm": bool(settings.LLM_API_KEY), "zhihu": zhihu_api.configured()}


@app.on_event("startup")
def _startup():
    init_db()
    # 固定评委测试账号改为**首次登录时惰性预置**（routers.login 内），启动路径不再建账号。
    # 2026-12-06 03:06 实测：把预置放后台 daemon 线程后冷启动仍连吃三个 503（首个 200 在 t+76s）。
    # 后台线程并不等于不阻塞——它要建 9 组织 + 灌首屏语料 + 两次 bcrypt，
    # 在 0.5 核上通过 GIL 争用拖慢健康检查响应，平台照样判容器没就绪。
    # 启动路径只做建表，就绪最快；账号在评委真正用它的那一刻才建，口令同事务生效。
    if os.getenv("ENABLE_SCHEDULER") == "1":
        from . import scheduler
        scheduler.start()
    # 评审期保活**不在应用里做**：走平台原生定时扩缩容（OperationMode=custom + TimerScale）。
    # 曾写过一版容器内自请求公网 /api/health 的保活线程，已删除，理由见 docs/开发日志.md V18：
    # ① 机器自请求会掺进「平台侧真实到达流量」这条最硬的证据里，削弱诚实性；
    # ② 自请求只能保住已经在跑的实例，缩容到零后没人能叫醒它，做不到「白天暖、夜里省」。
    # 可选：创建超管。必须显式提供 email + 足够长的密码，绝不回落任何默认口令，
    # 否则 ADMIN_PASSWORD 留空（os.getenv 对「已存在但为空」返回 ''）会造出空密码超管。
    email = (os.getenv("ADMIN_EMAIL") or "").strip()
    pw = os.getenv("ADMIN_PASSWORD") or ""
    if email:
        if len(pw) < 12:
            _log.warning(
                "已跳过超管创建：ADMIN_PASSWORD 未设置或短于 12 位。"
                "请设置强密码后重启（不会创建空密码/弱口令超管）。")
        else:
            from .models import User
            from .auth import hash_password
            db = SessionLocal()
            try:
                if not db.query(User).filter(User.email == email).first():
                    db.add(User(email=email, password_hash=hash_password(pw),
                                name="Admin", is_superuser=True)); db.commit()
                    _log.info("已创建超管账号（ADMIN_EMAIL）")
            finally:
                db.close()


_WEBAPP = Path(__file__).parent.parent.parent / "webapp"


@app.get("/")
def index():
    return FileResponse(_WEBAPP / "index.html")


app.mount("/", StaticFiles(directory=str(_WEBAPP), html=True), name="webapp")
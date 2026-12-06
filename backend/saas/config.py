"""应用配置（环境变量驱动，生产/开发分离）。"""
from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

import secrets as _secrets

ENV = os.getenv("ENV", "dev")
# 生产判定的**唯一口径**：大小写不敏感、接受 prod 别名、去首尾空白。
# 历史事故：本模块归一化判生产（密钥守卫），而 routers 四处用精确 == "production"，
# 平台注入 ENV=prod / Production / " production " 时密钥守卫按生产、业务守卫却按 dev → fail-open
# （匿名沙盒拿 pro 额度、/billing/subscribe 放行任意 owner 切 enterprise、OAuth cookie 不 secure）。
# 现在所有模块一律用 settings.IS_PROD，不再各自比字符串。
_IS_PROD = ENV.strip().lower() in ("production", "prod")

# 公开占位串黑名单：这些值随源码 / .env.example / 提交 ZIP 一起分发，
# 攻击者拿它就能离线签出任意用户（含超管）的 JWT。非空 ≠ 安全，必须一律拒绝。
_PUBLIC_PLACEHOLDERS = {
    "please-change-to-a-strong-random-secret-32b+",
    "please-change-to-a-strong-random-secret",
    "please-change-me", "change-me", "changeme", "change_me",
    "replace-me", "replaceme", "replace_me",
    "your-secret-key", "your_secret_key", "yoursecretkey",
    "your-jwt-secret", "your_jwt_secret", "my-secret-key",
    "secret", "secret-key", "secretkey", "supersecret", "super-secret",
    "jwt-secret", "jwt_secret", "jwtsecret", "dev-secret", "devsecret",
    "default", "default-secret", "insecure", "insecure-secret",
    "test", "test-secret", "example", "example-secret", "placeholder",
    "请设为强随机字符串", "请替换为强随机字符串", "占位符",
}
# 兜底：任何带「请修改 / 你的密钥 / 占位」语义的串都视为公开占位值
_PLACEHOLDER_RE = re.compile(
    r"(?i)(please[-_ ]?change|change[-_ ]?me|replace[-_ ]?me"
    r"|your[-_ ]?(?:secret|jwt|key)|placeholder|example[-_ ]?secret"
    r"|请设为|请替换|请填写|占位)")

_GEN_HINT = 'python -c "import secrets;print(secrets.token_urlsafe(48))"'


def _resolve_jwt_secret(raw: str) -> str:
    """校验 JWT 签名密钥：空值 / 公开占位串一律 fail-closed，生产另有长度与字符多样性下限。

    开发态留空时回落进程级随机密钥（重启即失效，不硬编码任何公开值）；
    校验用 strip 后的值，通过后原样返回 raw，保证既有合法密钥的签名结果逐字不变。
    """
    s = (raw or "").strip()
    probe = s.lower().strip("\"'")
    if probe and (probe in _PUBLIC_PLACEHOLDERS or _PLACEHOLDER_RE.search(probe)):
        raise RuntimeError(
            "JWT_SECRET 是公开占位值（随源码/示例分发，任何人都能据此伪造登录令牌）。"
            f"请改为强随机密钥：{_GEN_HINT}")
    if not s:
        if _IS_PROD:
            raise RuntimeError("生产环境必须设置 JWT_SECRET（禁用公开默认密钥）")
        return "dev-" + _secrets.token_hex(24)   # 开发：进程随机临时密钥，不硬编码公开值
    if _IS_PROD and (len(s) < 32 or len(set(s)) < 10):
        raise RuntimeError(
            "生产环境 JWT_SECRET 必须为 ≥32 字符、字符足够多样的强随机串。"
            f"生成方式：{_GEN_HINT}")
    return raw


_jwt_secret = _resolve_jwt_secret(os.getenv("JWT_SECRET", ""))


class Settings:
    APP_NAME = "舆情雷达 · Zhihu Brand Radar"
    VERSION = "1.0.0"
    ENV = ENV                      # 原始值，仅用于展示/日志；判定一律用 IS_PROD
    IS_PROD = _IS_PROD             # 生产判定唯一口径（大小写不敏感 + prod 别名 + 去空白）
    # 数据库：默认 SQLite（零运维）。换 PostgreSQL 需先补驱动——requirements 里没有
    # psycopg/asyncpg，直接改 DATABASE_URL 会 import 期崩，属待做增量而非现成能力。
    DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{(Path(__file__).parent.parent / 'data' / 'radar.db').as_posix()}")
    # 认证
    JWT_SECRET = _jwt_secret
    JWT_ALG = "HS256"
    ACCESS_TOKEN_MINUTES = int(os.getenv("ACCESS_TOKEN_MINUTES", "1440"))
    # 大模型（复用 OpenAI 兼容）
    LLM_API_KEY = os.getenv("LLM_API_KEY", "")
    LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    LLM_MODEL = os.getenv("LLM_MODEL", "qwen-plus")
    # 知乎开放平台
    ZHIHU_ACCESS_SECRET = os.getenv("ZHIHU_ACCESS_SECRET", "")
    # 知乎 OAuth 登录（赛事页面创建项目后领取 App ID/Key）
    ZHIHU_APP_ID = os.getenv("ZHIHU_APP_ID", "")
    ZHIHU_APP_KEY = os.getenv("ZHIHU_APP_KEY", "")
    ZHIHU_OAUTH_REDIRECT_URI = os.getenv("ZHIHU_OAUTH_REDIRECT_URI", "")
    # 计费/配额（按订阅档位）
    PLANS = {
        "free": {"seats": 1, "monitors": 1, "mentions_per_month": 200, "price_monthly": 0},
        "pro": {"seats": 5, "monitors": 10, "mentions_per_month": 5000, "price_monthly": 299},
        "enterprise": {"seats": 50, "monitors": 100, "mentions_per_month": 100000, "price_monthly": 1999},
    }
    CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]
    RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "120"))
    # 全站真实大模型月度预算（单位：LLM 调用次数），**与按组织的订阅配额是两回事**。
    #
    # 【为什么必须有这道闸门】`/auth/demo-login` 是一条**无鉴权 POST**：任何人都能拿到一套新沙盒。
    # 而 `prune_demo_sandboxes` 清理旧沙盒时会连 `UsageRecord` 一起删（外键所迫），
    # 于是「按组织算的月度配额」会随换沙盒**归零重置** —— 匿名者可以无限循环白嫖真实大模型。
    # 演示沙盒原先在生产恒 free(200) 就是为了堵这个洞（见 demo_login 旧注释）。
    # 现在评委入口升到 pro(5000)，必须同时补一道**不随沙盒清理消失**的全站闸门，
    # 否则等于把主办方的付费 Key 开放给任意人。计数落在独立表 llm_budget，prune 碰不到它。
    LLM_MONTHLY_BUDGET = int(os.getenv("LLM_MONTHLY_BUDGET", "20000"))
    # 仅当直连对端是可信反代时才采信 X-Forwarded-For，否则攻击者可伪造该头绕过限流
    TRUSTED_PROXIES = {p.strip() for p in os.getenv("TRUSTED_PROXIES", "").split(",") if p.strip()}


settings = Settings()
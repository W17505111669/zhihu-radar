"""API 路由层：认证/组织/监控/提及/告警/报告/计费/仪表盘/管理。版本化 /api/v1。"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import secrets
import threading
import time
from collections import Counter
from contextlib import nullcontext
from functools import lru_cache
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, PlainTextResponse, HTMLResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select, func, desc, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .database import get_db, SessionLocal
from .config import settings
from .models import User, Organization, Membership, Monitor, Mention, Alert, Report, HotTopic, RedTeamRun
from .auth import hash_password, verify_password, create_token, current_user, current_org, require_role
from . import services
from . import quality as Q
from . import seed_corpus
from . import real_corpus
from . import intelligence
from . import copilot
from . import ammo
from . import briefing
from . import growth
from . import oauth as zhihu_oauth
from ..llm import LLMConfig
from .. import zhihu_api

api = APIRouter(prefix="/api/v1")


def _cfg():
    # 单一事实来源：与 config.Settings / .env.example 一致，避免 llm.py 默认值分叉
    # 超时收敛到 60s（可用 LLM_TIMEOUT 覆盖）：默认 120s 会让慢请求长时间独占线程与 DB 连接
    try:
        _to = float(os.getenv("LLM_TIMEOUT", "60"))
    except (TypeError, ValueError):
        _to = 60.0
    return LLMConfig(api_key=settings.LLM_API_KEY, base_url=settings.LLM_BASE_URL.rstrip("/"),
                     model=settings.LLM_MODEL, timeout=max(5.0, _to))


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "org"
    return f"{s}-{secrets.token_hex(3)}"


def _page(limit: int, offset: int, cap: int) -> tuple[int, int]:
    """分页参数钳制：limit ∈ [1, cap]，offset ≥ 0。非法值收敛到边界，不 500。"""
    return max(1, min(cap, int(limit))), max(0, int(offset))


# ---------------- 真实语料空间的「绝不注入虚构内容」单一判据 ----------------
# 落地页 C 位承诺「两条通道分库、分别标注，绝不混淆」。这句话要成立，
# **每一条会往库里写虚构内容的路径**都必须认真实组织，不能只挡住列表页的自动灌数。
# 实测漏过三处：POST /hot-topics/refresh（空态 notice 恰好把评委指向这颗按钮）、
# POST /monitors/{id}/run?demo=true（运行失败的兜底按钮）、GET /hot-radar 的 demo 回退。
REAL_ORG_PREFIX = "realcorpus-"
REAL_ORG_NO_DEMO_NOTICE = (
    "真实语料空间不注入演示话题、演示告警等任何虚构内容。"
    "本空间的提及明细全部为知乎官方接口真实采集，条条带原帖链接；"
    "热榜/实时告警需要配置 ZHIHU_ACCESS_SECRET 后走官方接口。"
    "想看告警、简报、红蓝对抗等完整功能矩阵，请回登录页点「⚡ 离线演示智库」（原创虚构、单独分库）。"
)


def _is_real_org(org: Organization) -> bool:
    return (org.slug or "").startswith(REAL_ORG_PREFIX)


def _quota_lock(org: Organization, metered: bool):
    """计费路径才串行化：「配额闸门 → LLM 调用 → 记账」整段持组织锁，堵并发超卖
    （与 run_monitor / retry_mention 同一把锁；这些服务内部不再取该锁，无死锁）。
    零成本演示/离线只读路径不占锁，避免把不计量请求也排成队。"""
    return services._org_lock(org.id) if metered else nullcontext()


# ---------------- V12 证据摘要投影 ----------------
# 只做在投影层：voc/export、kols/export、briefing.build_intel、ammo、growth 与反幻觉接地校验
# 都直接调 intelligence.*，它们必须继续拿到**完整逐字原文**。一旦在域层截断，
# 导出与 HTML 战报的「原文接地率 100%」承诺当场崩掉，而 pytest 查不出来。
_EV_KEEP = ("mention_id", "author", "upvotes", "sentiment", "risk_level", "url",
            "event_key", "collections", "comment_count", "title", "topics", "is_demo",
            # V24 真实性五键：漏在这里，危机卡/Battlecard/VOC/KOL/副驾驶五条证据链
            # 就只剩情感徽标，一条疑似软广被绿标「真实采集」单独上屏，比不标更易误读。
            "authenticity", "ad_ratio", "ad_evidence", "has_ad_component", "authenticity_reason")


def _brief_ev(ev: dict, cap: int) -> dict:
    """证据摘要：浅拷贝 ev，content 换成**原文前缀**（逐字子串，绝不改写/生成摘要），
    删掉 comments / author_meta / question 三块重负载，补 content_chars / truncated。

    浅拷贝而非原地改是硬要求：intelligence.kols 的 lists 与 kols 是同一批 dict 引用，
    原地改会污染域层返回的对象，导出/战报跟着一起被截断。
    """
    src = ev.get("content") or ""
    out = {k: ev[k] for k in _EV_KEEP if k in ev}
    out["content"] = src[:cap]
    out["content_chars"] = len(src)
    out["truncated"] = len(src) > cap
    cc = ev.get("comment_count")
    out["comment_count"] = _int0(len(ev.get("comments") or []) if cc is None else cc)
    return out


# 热榜观点没有 mention_id，回拉走 /hot-topics/{tid}，故 keep 名单与 _brief_ev 不同：
# 去掉 collections/url/mention_id，保留 authenticity/risk_reason（前端阵营卡要按这两项判水军与风险）。
_HOT_OP_KEEP = ("author", "upvotes", "sentiment", "risk_level", "authenticity",
                "risk_reason", "topics", "event_key", "is_demo",
                # V24 真实热榜观点：接口 ContentToken + 真实回答链接 + 摘要标记 + 真实性判定依据。
                # 少了 url，「查看知乎原文」整块消失。
                "external_id", "url", "is_summary", "content_type", "analyzed",
                "ad_ratio", "has_ad_component", "authenticity_reason")
# lean 投影刻意**不带 title / ad_evidence**：
#   title 就是父话题标题，逐条重复 80 次纯冗余（前端热榜观点卡不读它，读的是话题标题）；
#   ad_evidence 是原文逐字证据数组，可能上百字 × 每条观点。
# 两者只走单话题详情（完整分支是 {**o} 全量透传，一条不少）。
# 实测：带上它们会让 limit=20 的响应达 109 KB，撞穿 96 KB 体积闸门。


def _lean_opinion(o: dict, cap: int = 200) -> dict:
    """热榜观点 lean 投影。**content 键名不许改**——前端 topicCamps 直接读 o.content。"""
    src = o.get("content") or ""
    out = {k: o[k] for k in _HOT_OP_KEEP if k in o}
    out["content"] = src[:cap]
    out["content_chars"] = len(src)
    out["truncated"] = len(src) > cap
    cc = o.get("comment_count")
    n_local = len(o.get("comments") or [])
    # 缺失 ≠ 0：真实热榜观点（question_answers）既不返回评论数、也没有评论楼，
    # 两者都不知道时投影 None → 前端印「未返回」，绝不拿 0 冒充「真的没人评论」。
    out["comment_count"] = _int0(cc) if cc is not None else (_int0(n_local) if n_local else None)
    # 与 intelligence._ev_top 同一条规则：**只发前端真能渲染的量**。
    # authBadges 对「真实用户且无推广标记」返回 []，authTip 根本不弹 ——
    # 重判后热榜 148/150 是 real_user，比例/软标/判定理由在卡面上永远用不到，
    # 却要给每条付 ~110 B（CJK 3 字节/字），实测把默认页从 95.7 KB 顶到 107.0 KB。
    # **authenticity 本身必须留**：阵营推导与 lean 契约都按它区分水军/反串，
    # 删了会让 topicCamps 把疑似软广当真实用户算进阵营（test_saas 的 lean 契约钉着）。
    # 完整判定依据在「查看全文」回拉单话题详情时原样取回，不丢信息。
    if (out.get("authenticity") in ("", "real_user", None)) and not out.get("has_ad_component"):
        for k in ("ad_ratio", "has_ad_component", "authenticity_reason"):
            out.pop(k, None)
    # 空值键不下发：question_answers 不给 event_key，80 条空串也要付 ~1.2 KB。
    # 只删「空字符串」，**绝不删 None** —— None 是「接口未返回」，前端要靠它印「未返回」。
    for k in [k for k, v in out.items() if v == "" and k != "content"]:
        out.pop(k, None)
    return out


def _op_budget(lim: int) -> int:
    """大 limit 守护：响应体积 ≈ 话题数 × 每话题观点全文，是乘积关系。
    页面越大越削观点深度而不是削话题数，保证总榜覆盖面不失真；
    被削时置 opinions_truncated，前端按话题回拉 /hot-topics/{tid} 取全量。
    前端恒发 limit=20，所以默认档位保留全部 3–4 条对立观点。"""
    return 4 if lim <= 20 else (2 if lim <= 30 else (1 if lim <= 40 else 0))


# ---------------- 认证 ----------------
class RegisterBody(BaseModel):
    email: EmailStr
    password: str
    name: str = ""
    org_name: str = "我的团队"


class LoginBody(BaseModel):
    email: EmailStr
    # 空密码在 schema 层直接拒（配合超管创建守卫，堵「空密码超管」一条请求接管）。
    # 不设 6 位下限：登录失败必须统一 401，短密码仍交 verify_password 判定，
    # 否则「密码错误」会变成 422 校验错（tests/test_saas.py:42 用 5 位密码断言 401）。
    password: str = Field(min_length=1)


@api.post("/auth/register")
def register(b: RegisterBody, db: Session = Depends(get_db)):
    if len(b.password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    if db.execute(select(User).where(User.email == b.email)).scalar_one_or_none():
        raise HTTPException(409, "邮箱已注册")
    u = User(email=b.email, password_hash=hash_password(b.password), name=b.name or b.email.split("@")[0])
    db.add(u); db.commit()
    o = Organization(name=b.org_name, slug=_slug(b.org_name), plan="free")
    db.add(o); db.commit()
    db.add(Membership(user_id=u.id, org_id=o.id, role="owner")); db.commit()
    return {"token": create_token(u.id), "user": {"id": u.id, "email": u.email, "name": u.name}, "org_id": o.id}


@api.post("/auth/login")
def login(b: LoginBody, db: Session = Depends(get_db)):
    u = db.execute(select(User).where(User.email == b.email)).scalar_one_or_none()
    # 固定评委账号**惰性预置**：容器磁盘是临时盘 + 缩容到零，启动时预置会拖慢就绪
    # （实测冷启动 76s、连吃三个 503）。改成评委真正拿公布口令来登录的这一刻才建，
    # 口令与账号同事务落库，不存在「账号已在、口令未生效」的窗口。
    if settings.IS_PROD and b.email == JUDGE_EMAIL and (
            u is None or not u.is_active or not verify_password(JUDGE_PASSWORD, u.password_hash)):
        ensure_fixed_judge()
        db.expire_all()
        u = db.execute(select(User).where(User.email == b.email)).scalar_one_or_none()
    if not u or not verify_password(b.password, u.password_hash):
        raise HTTPException(401, "邮箱或密码错误")
    orgs = [{"id": m.org_id, "name": m.org.name, "role": m.role} for m in u.memberships]
    return {"token": create_token(u.id), "user": {"id": u.id, "email": u.email, "name": u.name, "is_superuser": u.is_superuser}, "orgs": orgs}


@api.get("/auth/me")
def me(u: User = Depends(current_user), db: Session = Depends(get_db)):
    orgs = [{"id": m.org_id, "name": m.org.name, "role": m.role, "plan": m.org.plan} for m in u.memberships]
    return {"id": u.id, "email": u.email, "name": u.name, "is_superuser": u.is_superuser, "orgs": orgs}


# demo-login 专用小限流桶：一次匿名请求要写 ~450 行演示数据
# （9 组织 + 1 user + 9 membership + 1 监控 + 300 提及 + 100 话题行 + 68 告警 + 1 简报；
#  V12 起只灌默认首屏大疆，其余 8 空间由 auth.current_org 的懒加载在评委首访时才落库，
#  单次写入行数从 ~4300 降到 ~450，但匿名入口的成本仍远高于普通写接口，不能只靠全站 120 writes/min/IP 兜底）。
# 默认 10 次/分钟/IP（= 全站写限流的 1/12）：容器前网关的内网 IP 若未登记进 TRUSTED_PROXIES，
# XFF 不采信 → 全场评委共用一个桶，原来的 1/40（3 次/分钟）会让第 4、5 位评委在 C 位按钮下直接吃到 429。
# 10 次/分钟 ≈ 4.5 千行演示写入/分钟，仍远紧于全站 120 writes/min，随 RATE_LIMIT_PER_MIN 同比缩放。
_DEMO_RL: dict = {}
_DEMO_RL_LOCK = threading.Lock()


def _demo_ip(request: Request) -> str:
    """与 main._client_ip 同口径：只有直连对端确是可信反代时才采信 XFF（防伪造绕过）。"""
    peer = request.client.host if request.client else "?"
    xff = request.headers.get("x-forwarded-for")
    if xff and peer in settings.TRUSTED_PROXIES:
        return xff.split(",")[0].strip()
    return peer


def _demo_rate_ok(ip: str) -> bool:
    limit = max(1, settings.RATE_LIMIT_PER_MIN // 12)
    now = time.time()
    with _DEMO_RL_LOCK:
        if len(_DEMO_RL) > 5000:            # 防无界内存增长
            for k in [k for k, v in _DEMO_RL.items() if not v or now - v[-1] >= 60]:
                _DEMO_RL.pop(k, None)
        h = [t for t in _DEMO_RL.get(ip, []) if now - t < 60]
        ok = len(h) < limit
        if ok:
            h.append(now)
        _DEMO_RL[ip] = h
        return ok


# 评委入口（一键演示 / 真实语料 / 固定测试账号）一律专业档 5000 次/月/组织。
#
# 【为什么改】原先生产恒 free(200)，评委跑 6 次监控（每次分析 30 条）或玩 28 次红蓝对抗
# 就撞 402「配额已用尽，请升级套餐」，而生产没有支付回调、升级按钮也返回 402 —— 直接卡死。
# 那是我们自己的收费闸门把评委拦住了，不是功能坏了。真实客户注册仍走 free（见 register）。
#
# 【为什么敢改】free 原本是为了堵「匿名一条 POST 白嫖真实大模型」：demo-login 无鉴权，
# 且 prune 清沙盒时连 UsageRecord 一起删 → 按组织的配额会随换沙盒归零。
# 现在这个洞由**全站预算闸门** services.global_llm_left()（表 llm_budget，prune 碰不到）堵住，
# 与订阅档位解耦。两道闸门都在 _need_quota 里，缺一不可。
_SANDBOX_PLAN = "pro"


def _ensure_sandbox_plan(db: Session, orgs) -> None:
    """复用路径也要升档：已存在的沙盒组织可能是在旧代码下建的 free。

    固定评委账号走 _demo_reuse 提前 return，不做这一步的话它在公网永远是 free，
    改了上面的常量也没用。**必须覆盖该账号的全部 9 个空间**，只升首屏大疆没有意义。
    幂等：全部已是目标档位就一行都不写。
    """
    dirty = [o for o in orgs if o is not None and o.plan != _SANDBOX_PLAN]
    if not dirty:
        return
    for o in dirty:
        o.plan = _SANDBOX_PLAN
    db.commit()


def _demo_reuse(db: Session, first_slug: str):
    """同一 sandbox 已建好沙盒 → 纯 SELECT 复用（不灌数据、不扣新沙盒配额）。

    档位升级放在 _demo_payload 里做，因为那里才拿得到该账号的**全部** 9 个组织。
    """
    existing = db.execute(select(Organization).where(Organization.slug == first_slug)).scalar_one_or_none()
    if not existing:
        return None
    mem = db.execute(select(Membership).where(Membership.org_id == existing.id)).scalars().first()
    u = db.get(User, mem.user_id) if mem else None
    return _demo_payload(db, u, reused=True) if u else None


@api.post("/auth/demo-login")
def demo_login(request: Request, sandbox: str = "", db: Session = Depends(get_db)):
    """评委免注册一键进入 **9 大产业实战空间**（2790 条演示讨论，其中 1055 条 ≥500 字长文 + 100 大热门话题）。

    隔离与幂等兼顾：
    - 不同评委之间仍是**独立沙盒**（随机 tag），互不污染；
    - 同一浏览器可带 `?sandbox=<8-32位hex>` 复用同一套沙盒 → 重复点击不再重复灌数据（幂等）。
    九组织 + 首屏大疆语料单事务提交，不调用大模型，冷启动秒级完成；其余 8 空间首访时懒加载。
    沙盒一律专业档（5000 次/月/组织），评委不会撞配额墙；匿名白嫖由**全站预算闸门**
    （services.global_llm_left，表 llm_budget 不随沙盒清理归零）兜住，见 _SANDBOX_PLAN 注释。
    """
    return _demo_login(request, sandbox, db)


def _demo_login(request: Request, sandbox: str, db: Session, fixed_password: str = ""):
    """demo-login 的实现体。`fixed_password` **只在进程内**由 ensure_fixed_judge 传入，
    绝不作为 HTTP 参数暴露 —— 否则任何人都能用 ?sandbox=cafe0001&fixed_password=...
    改掉公布给评委的测试账号口令。

    给了固定口令就**在同一事务里**用它建账号，而不是先随机口令 commit、再另起一段事务改口令：
    后者在冷启动最慢的那几秒里存在「账号已存在但公布口令还没生效」的窗口，评委照文档登录必 401。
    """
    tag = sandbox if re.fullmatch(r"[a-f0-9]{8,32}", sandbox or "") else secrets.token_hex(4)
    first_slug = f"judge-dji-{tag}"
    reused = _demo_reuse(db, first_slug)
    if reused is not None:                         # 幂等：同一 sandbox 直接复用，不重复预置
        return reused
    # 闸门必须在复用分支之后：复用是纯 SELECT，扣新沙盒额度只会把反复进入的评委自己挡在门外；
    # 真正昂贵的新建沙盒仍受本桶 + 全站写限流双重约束。
    if not _demo_rate_ok(_demo_ip(request)):
        raise HTTPException(429, "演示入口请求过于频繁，请稍后再试")

    plan = _SANDBOX_PLAN
    # 沙盒 User 在 prune 时只停用、不物理删除（避免悬空外键），所以同一 tag 再来必须复用该行；
    # 无条件 INSERT 会撞 users.email 唯一索引，让该浏览器永久 500 进不了演示。
    _email = f"judge+{tag}@brandradar.demo"
    _pw = fixed_password or secrets.token_urlsafe(24)
    try:
        u = db.execute(select(User).where(User.email == _email)).scalar_one_or_none()
        if u is None:
            u = User(email=_email, password_hash=hash_password(_pw), name="评委体验")
            db.add(u); db.flush()
        else:
            u.is_active = True
            u.password_hash = hash_password(_pw)
            db.flush()
        now = dt.datetime.now(dt.timezone.utc)
        pairs = []
        for s in seed_corpus.SPACES:
            o = Organization(name=f"{s['short']}（演示）", slug=f"judge-{s['key']}-{tag}", plan=plan)
            db.add(o); pairs.append((s, o))
        db.flush()
        db.add_all([Membership(user_id=u.id, org_id=o.id, role="owner") for _, o in pairs])
        # V12 懒加载：9 个组织 + 9 份成员资格立刻建好（下拉与跨空间总榜马上能看到 9 个空间），
        # 但只灌默认首屏大疆的语料，其余 8 个留空壳，由 auth.current_org 在评委首次切过去时才落库。
        # 这样单次 demo-login 的 SQLite 增量从 61 MB 级降到 3 MB 级，冷启动也不再随空间数线性变慢。
        first_space, first_org = pairs[0]
        seed_corpus.seed_space(db, first_org, first_space, now)   # 监控 + 长文提及 + 风险/爆发告警 + 逐字接地简报
        seed_corpus.seed_hot_topics(db, first_org, seed_corpus.serve_hot_topics())
        db.commit()                                    # 单事务落库；演示数据绝不外发 webhook
        seed_corpus.checkpoint_wal(db)                 # 复位 WAL，否则增量里一半是没人合并的 -wal 文件
    except IntegrityError:
        # 并发同一 sandbox：两个请求都查到 None，败者撞 users.email / organizations.slug 唯一索引。
        # 与 OAuth 回调不同，这里不该 409——胜者建的就是同一套沙盒，rollback 后重查直接复用；
        # 否则 500 的 text/plain 会让前端 res.json() 解析失败，退化成「请求失败」。
        db.rollback()                                  # 丢弃败者半成品，session 回到可查状态
        reused = _demo_reuse(db, first_slug)
        if reused is not None:
            return reused
        raise HTTPException(400, "演示沙盒创建冲突，请稍后重试")
    services.prune_demo_sandboxes(db)
    return _demo_payload(db, u, reused=False)


# ── 固定评委测试账号 ────────────────────────────────────────────────────────────
# 官方交付清单原文：「设有登录功能时同步提供测试账号密码」。一键免密入口更好用，但登录框仍在，
# 所以必须另给一个**口令固定、每次都存在**的账号。容器磁盘是临时盘且缩容到零，
# 部署时手工注册一次会在下次冷启动后消失 —— 只能在每次启动时幂等重建。
JUDGE_TAG = "cafe0001"                                  # 必须匹配 demo-login 的 [a-f0-9]{8,32}
JUDGE_EMAIL = f"judge+{JUDGE_TAG}@brandradar.demo"
JUDGE_PASSWORD = "Radar2026Judge"


def ensure_fixed_judge() -> None:
    """生产启动时确保固定评委账号存在且口令为文档公布值。非生产不动（本机开发账号不受影响）。

    走的是与 `/auth/demo-login` **完全相同**的落库路径（同一段代码，不另写一份播种逻辑），
    因此九空间、懒加载、专业档、告警/简报全都一致；差别只有口令固定 + 不被 prune 清理。
    """
    if not settings.IS_PROD:
        return
    from starlette.requests import Request as _Req
    scope = {"type": "http", "method": "POST", "path": "/api/v1/auth/demo-login",
             "headers": [], "query_string": b"", "client": ("127.0.0.1", 0),
             "server": ("127.0.0.1", 80), "scheme": "http"}
    db = SessionLocal()
    try:
        # 固定口令在**同一事务**里写入：账号一出现，公布的口令就已经生效。
        # 从前是「demo_login 先用随机口令 commit → 返回后第二段事务改口令」，
        # 而这段跑在后台线程里、恰好与冷启动最慢的几秒重合，评委照文档登录会拿到 401。
        _demo_login(_Req(scope), JUDGE_TAG, db, fixed_password=JUDGE_PASSWORD)
        u = db.execute(select(User).where(User.email == JUDGE_EMAIL)).scalar_one_or_none()
        # 复用路径（_demo_reuse 提前 return）不会改口令，这里兜底校正一次。
        if u is not None and (not u.is_active or not verify_password(JUDGE_PASSWORD, u.password_hash)):
            u.is_active = True
            u.password_hash = hash_password(JUDGE_PASSWORD)
            db.commit()
    except Exception as e:                  # 预置失败不该拒绝开机：一键免密入口仍可用
        db.rollback()
        logging.getLogger(__name__).warning("固定评委账号预置失败（不影响一键体验）：%s", e)
    finally:
        db.close()


@api.post("/auth/real-login")
def real_login(request: Request, sandbox: str = "", db: Session = Depends(get_db)):
    """评委免注册一键进入**真实采集语料**空间：全部条目来自知乎官方开放接口，带真实知乎链接。

    与 `/auth/demo-login`（离线演示智库，内容虚构、url 留空）是两条互不混淆的入口：
    这条入口的每一条正文、赞同、作者、链接都是真实采集结果，采集口径与时间随包留证
    （backend/saas/real_corpus.json + docs/真实数据质量策略.md）。
    幂等：同一浏览器带 `?sandbox=<hex>` 复用同一套；按 external_id 去重，绝不重复入库。
    """
    if not real_corpus.available():
        raise HTTPException(404, "本部署未随包真实采集语料，请改用离线演示入口或配置 ZHIHU_ACCESS_SECRET 自行采集")
    tag = sandbox if re.fullmatch(r"[a-f0-9]{8,32}", sandbox or "") else secrets.token_hex(4)
    slug = f"realcorpus-{tag}"
    plan = _SANDBOX_PLAN        # 评委入口恒专业档，见 _SANDBOX_PLAN 注释
    _email = f"realjudge+{tag}@brandradar.demo"
    existing = db.execute(select(Organization).where(Organization.slug == slug)).scalar_one_or_none()
    if existing is None and not _demo_rate_ok(_demo_ip(request)):
        raise HTTPException(429, "演示入口请求过于频繁，请稍后再试")
    try:
        u = db.execute(select(User).where(User.email == _email)).scalar_one_or_none()
        if u is None:
            u = User(email=_email, password_hash=hash_password(secrets.token_urlsafe(24)), name="评委·真实语料")
            db.add(u); db.flush()
        else:
            u.is_active = True
            u.password_hash = hash_password(secrets.token_urlsafe(24))
            db.flush()
        if existing is None:
            existing = Organization(name="知乎真实语料 · 官方接口采集", slug=slug, plan=plan)
            db.add(existing); db.flush()
            db.add(Membership(user_id=u.id, org_id=existing.id, role="owner"))
        # 旧代码建的 free 真实语料空间同样升档（幂等）。
        _ensure_sandbox_plan(db, [existing])
        # 并发闸门：seed_real 的 external_id 去重集合是**从库里读一次快照**，
        # 两个并发事务会读到同一份 seen 然后各插一遍（Mention 无 (org_id,external_id) 唯一约束），
        # 结果同一条真实内容入库两次。复用路径尤其容易撞上（同一浏览器双击 / 两个标签页）。
        # 与 hot_topics_list / seed_demo 同一把组织锁、同 2s 超时；抢不到不 500。
        lock = services._org_lock(existing.id)
        if not lock.acquire(timeout=2):
            raise HTTPException(400, "该真实语料空间正在装载，请稍后重试")
        try:
            r = real_corpus.seed_real(db, existing)
            db.commit()
        finally:
            lock.release()
        seed_corpus.checkpoint_wal(db)
    except IntegrityError:
        db.rollback()
        existing = db.execute(select(Organization).where(Organization.slug == slug)).scalar_one_or_none()
        if existing is None:
            raise HTTPException(400, "真实语料沙盒创建冲突，请稍后重试")
        # **User 也必须重查**：并发首次进入时败者撞 users.email 唯一索引，
        # rollback 后原来那个 u 从未落库（u.id 为 None）。只重查 Organization 的话
        # create_token(u.id) 会签出 sub="None" 的 JWT —— 接口 200、数字全对，
        # 但评委下一个请求必然 401「登录已失效」。demo_login 的同类兜底走 _demo_reuse
        # 从库重查 User，这里必须对齐。
        u = db.execute(select(User).where(User.email == _email)).scalar_one_or_none()
        if u is None:
            raise HTTPException(400, "真实语料沙盒创建冲突，请稍后重试")
        r = {"added": 0, "skipped": 0, "monitors": 0}
    total = db.execute(select(func.count(Mention.id)).where(Mention.org_id == existing.id)).scalar() or 0
    # 真实语料沙盒同样有界化：真实入口升到主按钮后，每次新体验一套约 2679 条，
    # 不清理就是无界增长。prune 只认精确 slug，真实客户组织一律不动。
    services.prune_demo_sandboxes(db)
    # **DB 派生口径**：corpus_total 取的是库内实数，而 stats 取的是随包 JSON。
    # 两者在「语料重建后条数变少」「旧沙盒只插不更」时会不相等，
    # 前端若拿 JSON 的 real_url 去除 DB 的 total，就会显示「真实链接 2679/3000」这种假暗示缺链接。
    # 所以另给一份纯 DB 派生的数，前端一律用它。
    _base = [Mention.org_id == existing.id]
    db_stats = {
        "real_url": db.execute(select(func.count(Mention.id)).where(
            *_base, Mention.url.isnot(None), Mention.url != "")).scalar() or 0,
        "deep": db.execute(select(func.count(Mention.id)).where(
            *_base, Mention.content_chars >= 1000)).scalar() or 0,
        "long": db.execute(select(func.count(Mention.id)).where(
            *_base, Mention.content_chars >= 500)).scalar() or 0,
    }
    return {"token": create_token(u.id), "org_id": existing.id, "real": True,
            "orgs": [{"id": existing.id, "name": existing.name, "role": "owner", "plan": existing.plan}],
            "corpus_total": total, "new": r.get("added", 0), "lazy": False,
            "db_stats": db_stats,
            "stats": real_corpus.stats(), "notice": real_corpus.NOTICE}


def _comments_len_col():
    """评论楼**实载条数**的 SQL 表达式。

    不能用 Mention.comment_count：那是知乎声明的评论总数（全库 493,704），
    而随包语料真正携带的评论楼只有 8,598 条，两者差 57 倍，拿它当总榜口径就是虚报。
    在 SQL 侧算长度，避免为拿一个计数把 2790 条提及的评论 JSON 全量搬进进程。
    """
    fn = func.json_length if settings.DATABASE_URL.startswith("mysql") else func.json_array_length
    return func.coalesce(fn(Mention.comments), 0)


def _stats_rows(rows) -> dict:
    """跨空间口碑总榜的**唯一**聚合公式。
    rows 元素 = (sentiment, upvotes, risk_level, 评论楼条数, 正文字符数)。

    已灌空间喂 DB 查出来的行，未灌空间喂随包语料构造的游离 Mention —— 两条路径共用本函数，
    口径不可能分叉。health_score 用已 round 到 3 位的比值计算，前端可按返回值逐字复算。

    long_count / deep_count 与前端徽章规则同源（RP_LONG=500 / RP_DEEP=1000）：
    总榜文案不许把全部条目都叫「长文」，那会和同一 App 里的字数徽章当场互相打脸。
    """
    n = neg = high = comments = long_n = deep_n = 0
    w_total = w_neg = 0.0
    for senti, up, risk, nc, chars in rows:
        n += 1
        w = services.influence_weight(up)
        w_total += w
        if senti == "negative":
            neg += 1
            w_neg += w
        if risk in ("high", "critical"):
            high += 1
        comments += int(nc or 0)
        c = int(chars or 0)
        if c >= 500:
            long_n += 1
        if c >= 1000:
            deep_n += 1
    wn = round(w_neg / w_total, 3) if w_total else 0.0
    share = round(high / n, 3) if n else 0.0
    return {"mention_count": n, "comment_count": comments,
            "long_count": long_n, "deep_count": deep_n,
            "negative_ratio": round(neg / n, 3) if n else 0.0,
            "weighted_negative_ratio": wn, "high_risk_count": high,
            "health_score": max(0, min(100, round(100 - 70 * wn - 30 * share)))}


@lru_cache(maxsize=16)
def _corpus_space_stats(key: str) -> dict:
    """未灌空间的预算：用 seed_corpus._mention 造**游离** Mention（org_id/monitor_id 都是 0，
    绝不 add 进 session），再走与已灌空间同一套 _stats_rows。语料运行期不变，故可缓存。

    刻意不返回任何 mention_id：库里没有对应行，给出去前端点开就是 404。
    """
    space = seed_corpus.SPACE_BY_KEY[key]
    now = dt.datetime.now(dt.timezone.utc)
    ms = [seed_corpus._mention(0, 0, space, e, i, now)
          for i, e in enumerate(seed_corpus.serve_entries(key))]
    return _stats_rows([(m.sentiment, m.upvotes, m.risk_level, len(m.comments or []), len(m.content or "")) for m in ms])


def _sandbox_space_of(slug: str) -> Optional[dict]:
    """slug → 产业空间配置；非沙盒组织返回 None。闸门与 ensure_demo_space_seeded 完全同源。"""
    s = slug or ""
    if not services._sandbox_slug_re().fullmatch(s):
        return None
    return seed_corpus.SPACE_BY_KEY.get(seed_corpus.space_key_of_slug(s))


def _seeded_org_brands(db: Session, ids: list) -> set:
    """已灌判据 = (org_id, 该空间 brand) 的 Monitor 是否存在，与 ensure 的幂等判据同源。
    判据不同源会让「部分灌」状态下 demo-login 的 corpus_total 前后不相等。"""
    if not ids:
        return set()
    return {(oid, b) for oid, b in db.execute(select(Monitor.org_id, Monitor.brand).where(Monitor.org_id.in_(ids)))}


def _demo_payload(db: Session, u: User, reused: bool):
    order = {s["key"]: i for i, s in enumerate(seed_corpus.SPACES)}
    # 旧代码建的 free 沙盒在这里统一升档（含固定评委账号的复用路径）。
    _ensure_sandbox_plan(db, [m.org for m in u.memberships])

    def rank(name: str) -> int:
        for k, i in order.items():
            if name.startswith(seed_corpus.SPACE_BY_KEY[k]["short"]):
                return i
        return 99

    orgs = sorted([{"id": m.org_id, "name": m.org.name, "role": m.role, "plan": m.org.plan}
                   for m in u.memberships], key=lambda x: rank(x["name"]))
    ids = [o["id"] for o in orgs]
    total = db.execute(select(func.count(Mention.id)).where(Mention.org_id.in_(ids))).scalar() or 0
    # corpus_total 走**诚实混合口径**：已灌空间计 DB 实数，未灌沙盒空间累加随包语料条数。
    # 任何懒加载状态下恒等于随包语料实数（当前口径 3109 = 8 品牌 2959 + 热榜广场 150），
    # 且每条要么已在库、要么首访时从 serve_entries 确定性落库，
    # 不是写死的假数字。seeded_mentions / lazy 两个字段把真实状态如实标出来。
    have = _seeded_org_brands(db, ids)
    slugs = dict(db.execute(select(Organization.id, Organization.slug).where(Organization.id.in_(ids))).all()) if ids else {}
    pending = 0
    for oid in ids:
        space = _sandbox_space_of(slugs.get(oid, ""))
        if space and (oid, space["brand"]) not in have:
            pending += _corpus_space_stats(space["key"])["mention_count"]
    return {"token": create_token(u.id), "user": {"id": u.id, "email": u.email, "name": u.name},
            "org_id": orgs[0]["id"], "orgs": orgs, "demo": True, "reused": reused,
            "spaces": [{"key": s["key"], "name": s["name"], "short": s["short"], "icon": s["icon"]}
                       for s in seed_corpus.SPACES],
            "corpus_total": total + pending, "seeded_mentions": total, "lazy": pending > 0,
            "notice": seed_corpus.corpus_notice()}


_OVERVIEW_METHOD = (
    "健康分 = clamp(round(100 − 70×影响力加权负面比 − 30×高危占比), 0, 100)；"
    "影响力加权负面比 = Σlog2(赞同+2)（负面）/ Σlog2(赞同+2)（全部），高危占比 = high/critical 条数 / 总条数。"
    "已灌空间按数据库真实行聚合；未灌空间按**当前落库口径的随包语料**用同一套公式预算"
    "（真实语料优先：品牌空间 real_corpus.json、热榜广场 real_hot.json；缺失才逐空间回退 seed_corpus.json。"
    "构造游离对象计算，不落库、不返回 mention_id），首访该空间时确定性落库。"
    "评论数一律取评论楼实载条数，不是知乎声明的评论总数。")


@api.get("/orgs/overview")
def orgs_overview(u: User = Depends(current_user), db: Session = Depends(get_db)):
    """跨空间口碑总榜：一屏看完当前用户全部组织的口碑健康度。

    **刻意不依赖 current_org**：current_org 末尾挂着懒加载，一旦走它就会把 9 个空间全灌一遍，
    懒加载当场失效。这里只用 current_user + memberships 自己取组织，纯读不写。
    租户隔离：只统计当前用户 memberships 里的组织。
    """
    mems = list(u.memberships)
    ids = [m.org_id for m in mems]
    orgs = {o.id: o for o in db.execute(select(Organization).where(Organization.id.in_(ids))).scalars()} if ids else {}
    have = _seeded_org_brands(db, ids)
    order = {s["key"]: i for i, s in enumerate(seed_corpus.SPACES)}

    entries, seeded_ids = [], []
    for oid in ids:
        o = orgs.get(oid)
        if o is None:
            continue
        space = _sandbox_space_of(o.slug)
        seeded = (oid, space["brand"]) in have if space else True   # 真实客户组织的数据本来就在库里
        if seeded:
            seeded_ids.append(oid)
        entries.append((order.get(space["key"], 99) if space else 99, oid, o, space, seeded))
    entries.sort(key=lambda x: (x[0], x[1]))

    # 已灌空间一次查完（只取 5 个小列，绝不加载正文/评论 JSON 全文）
    # analyzed == True 是硬要求：分析失败落库的行 sentiment/risk 走模型默认值 neutral/low，
    # 混进来会稀释负面分母、把健康分抬到满分，还会和同屏 /dashboard（它带 analyzed 过滤）当场对不上数。
    grouped: dict = {oid: [] for oid in seeded_ids}
    if seeded_ids:
        for oid, senti, up, risk, nc, chars in db.execute(
                select(Mention.org_id, Mention.sentiment, Mention.upvotes, Mention.risk_level,
                       _comments_len_col(), func.coalesce(func.length(Mention.content), 0))
                .where(Mention.org_id.in_(seeded_ids), Mention.analyzed == True)):  # noqa: E712
            grouped[oid].append((senti, up, risk, nc, chars))
    hot_counts = dict(db.execute(select(HotTopic.org_id, func.count(HotTopic.id))
                                 .where(HotTopic.org_id.in_(ids)).group_by(HotTopic.org_id)).all()) if ids else {}

    spaces, any_demo = [], False
    for _, oid, o, space, seeded in entries:
        if seeded:
            st = _stats_rows(grouped.get(oid, []))
            n_hot = hot_counts.get(oid, 0)
        else:
            st = _corpus_space_stats(space["key"])
            n_hot = len(seed_corpus.serve_hot_topics())
        # 来源按**实际语料**判，不按「是不是沙盒空间」猜：换源后 9 个沙盒组织装的全是真实语料。
        any_demo = any_demo or (space is not None and seed_corpus.serve_is_demo(space["key"]))
        spaces.append({"org_id": oid, "name": o.name,
                       "short": space["short"] if space else o.name,
                       "icon": space["icon"] if space else "🏢",
                       "key": space["key"] if space else "",
                       "brand": space["brand"] if space else o.name,
                       "seeded": seeded, "hot_topic_count": n_hot, **st})
    return {"ok": True, "total_spaces": len(spaces),
            "total_mentions": sum(s["mention_count"] for s in spaces),
            "total_comments": sum(s["comment_count"] for s in spaces),
            # 长文/深度长测口径与前端徽章同源（≥500 / ≥1000 字），文案不许把全部条目都叫长文
            "total_long": sum(s["long_count"] for s in spaces),
            "total_deep": sum(s["deep_count"] for s in spaces),
            # 各空间热榜是同一份随包话题的副本，取最大值才是「有多少个话题」，求和会按空间数虚报
            "total_hot_topics": max((s["hot_topic_count"] for s in spaces), default=0),
            "spaces": spaces, "method": _OVERVIEW_METHOD,
            "notice": seed_corpus.corpus_notice()}


# ---------------- 知乎 OAuth 登录 ----------------
@api.get("/auth/zhihu/enabled")
def zhihu_enabled():
    return {"enabled": zhihu_oauth.configured()}


@api.get("/auth/zhihu/login")
def zhihu_login():
    if not zhihu_oauth.configured():
        raise HTTPException(400, "未配置知乎 OAuth（ZHIHU_APP_ID/APP_KEY/REDIRECT_URI）")
    state = zhihu_oauth.new_state()
    resp = RedirectResponse(zhihu_oauth.authorize_url(state))
    resp.set_cookie("zh_state", state, httponly=True, samesite="lax", max_age=600,
                    secure=settings.IS_PROD)
    return resp


@api.get("/auth/zhihu/callback")
def zhihu_callback(request: Request, authorization_code: Optional[str] = None, code: Optional[str] = None,
                   state: Optional[str] = None, db: Session = Depends(get_db)):
    code = authorization_code or code
    if not code:
        raise HTTPException(400, "回调缺少 authorization_code")
    cookie_state = request.cookies.get("zh_state")
    # 防 CSRF 的绑定物是**登录时种下的一次性 zh_state cookie**，不是回调里的 state：
    # 官方 OAuth 文档「已验证的协议偏差」明写「授权回调没有带回请求中的 state」
    # （2026-05-14 真实跑通实测），所以硬要求 state 必传会让真实授权 100% 失败。
    # 规则：无 cookie / 已消费 → 拒绝；回调**带了** state 就必须与 cookie 恒定时间一致；
    # 回调没带 state 时以 cookie 为准（攻击者拿不到受害者浏览器的 cookie，绑定仍成立）。
    # 与早期 backend/app.py 的实现保持同一口径。
    if (not cookie_state
            or (state and not secrets.compare_digest(state, cookie_state))
            or not zhihu_oauth.consume_state(cookie_state)):
        raise HTTPException(400, "state 校验失败，请从登录入口重新发起")
    try:
        tok = zhihu_oauth.exchange_token(code)
        zu = zhihu_oauth.get_user(tok["access_token"])
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    u = db.execute(select(User).where(User.zhihu_uid == zu["uid"])).scalar_one_or_none()
    if not u:
        # 合成邮箱可被抢注（zhihu_<uid>@oauth.zhihu 是公开可猜的）：唯一索引冲突必须
        # rollback + 409 友好提示，否则该知乎用户每次登录都 500，被永久锁死。
        try:
            u = User(email=f"zhihu_{zu['uid']}@oauth.zhihu", password_hash=hash_password(secrets.token_urlsafe(24)),
                     zhihu_uid=zu["uid"], name=zu["name"])
            db.add(u); db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "该邮箱已被占用，请先用密码登录后在设置中绑定知乎账号")
        o = Organization(name=f"{zu['name']}的团队", slug=_slug(zu["name"])); db.add(o); db.commit()
        db.add(Membership(user_id=u.id, org_id=o.id, role="owner")); db.commit()
    resp = RedirectResponse(f"/#zh_token={create_token(u.id)}")   # fragment 不落服务端日志
    resp.delete_cookie("zh_state")
    return resp


# ---------------- 组织 ----------------
class OrgBody(BaseModel):
    name: str


@api.get("/orgs")
def list_orgs(u: User = Depends(current_user)):
    return {"items": [{"id": m.org_id, "name": m.org.name, "role": m.role, "plan": m.org.plan} for m in u.memberships]}


@api.post("/orgs")
def create_org(b: OrgBody, u: User = Depends(current_user), db: Session = Depends(get_db)):
    o = Organization(name=b.name, slug=_slug(b.name)); db.add(o); db.commit()
    db.add(Membership(user_id=u.id, org_id=o.id, role="owner")); db.commit()
    return {"id": o.id, "name": o.name, "plan": o.plan}


@api.get("/orgs/current")
def cur_org(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    plan = settings.PLANS.get(org.plan, settings.PLANS["free"])
    seats = db.execute(select(func.count(Membership.id)).where(Membership.org_id == org.id)).scalar_one()
    monitors = db.execute(select(func.count(Monitor.id)).where(Monitor.org_id == org.id)).scalar_one()
    return {"id": org.id, "name": org.name, "plan": org.plan, "sub_status": org.sub_status,
            "limits": plan, "seats_used": seats, "monitors_used": monitors,
            "mentions_used": services.usage_this_month(db, org.id, "mention_analysis"), "mentions_left": services.quota_left(db, org),
            "webhook_configured": bool(org.webhook_url)}


class InviteBody(BaseModel):
    email: EmailStr
    role: str = "member"


@api.post("/orgs/invite")
def invite(b: InviteBody, org: Organization = Depends(require_role("owner", "admin")), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if b.role not in ("member", "admin"):
        raise HTTPException(400, "角色只能是 member 或 admin")
    caller = db.execute(select(Membership).where(Membership.user_id == user.id, Membership.org_id == org.id)).scalar_one_or_none()
    caller_role = caller.role if caller else ("owner" if user.is_superuser else "member")
    if b.role == "admin" and caller_role != "owner":
        raise HTTPException(403, "只有 owner 可授予 admin 角色")
    u = db.execute(select(User).where(User.email == b.email)).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "该邮箱尚未注册")
    plan = settings.PLANS.get(org.plan, settings.PLANS["free"])
    seats = db.execute(select(func.count(Membership.id)).where(Membership.org_id == org.id)).scalar_one()
    if seats >= plan["seats"]:
        raise HTTPException(402, "席位已满，请升级订阅")
    if db.execute(select(Membership).where(Membership.user_id == u.id, Membership.org_id == org.id)).scalar_one_or_none():
        raise HTTPException(409, "已是成员")
    db.add(Membership(user_id=u.id, org_id=org.id, role=b.role)); db.commit()
    return {"ok": True}


# ---------------- 监控 ----------------
class MonitorBody(BaseModel):
    name: str
    brand: str = ""
    keywords: list[str] = []
    competitors: list[str] = []
    schedule_minutes: int = 60


@api.get("/monitors")
def list_monitors(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    ms = db.execute(select(Monitor).where(Monitor.org_id == org.id).order_by(desc(Monitor.id))).scalars().all()
    ids = [m.id for m in ms]
    # 一条 group_by 取代「每监控一次 COUNT」的 N+1（enterprise 100 监控 = 100 条查询/次）
    counts = dict(db.execute(select(Mention.monitor_id, func.count(Mention.id))
                             .where(Mention.monitor_id.in_(ids)).group_by(Mention.monitor_id)).all()) if ids else {}
    out = []
    for m in ms:
        cnt = counts.get(m.id, 0)      # 无提及的监控补 0，字段与口径不变
        out.append({"id": m.id, "name": m.name, "brand": m.brand, "keywords": m.keywords, "competitors": m.competitors,
                    "schedule_minutes": m.schedule_minutes, "is_active": m.is_active, "mention_count": cnt,
                    "last_run_at": m.last_run_at.isoformat() if m.last_run_at else None})
    return {"items": out}


@api.post("/monitors")
def create_monitor(b: MonitorBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    plan = settings.PLANS.get(org.plan, settings.PLANS["free"])
    cnt = db.execute(select(func.count(Monitor.id)).where(Monitor.org_id == org.id)).scalar_one()
    if cnt >= plan["monitors"]:
        raise HTTPException(402, "监控数已达上限，请升级订阅")
    m = Monitor(org_id=org.id, name=b.name, brand=b.brand or b.name, keywords=b.keywords, competitors=b.competitors, schedule_minutes=b.schedule_minutes)
    db.add(m); db.commit()
    return {"id": m.id, "name": m.name}


@api.delete("/monitors/{mid}")
def delete_monitor(mid: int, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    m = db.get(Monitor, mid)
    if not m or m.org_id != org.id:
        raise HTTPException(404, "监控不存在")
    db.delete(m); db.commit()
    return {"ok": True}


@api.post("/monitors/{mid}/run")
def run_monitor(mid: int, demo: bool = False, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    m = db.get(Monitor, mid)
    if not m or m.org_id != org.id:
        raise HTTPException(404, "监控不存在")
    if demo:
        # 真实语料空间拒绝任何虚构注入：这条路径是「运行失败 → 载入演示数据」兜底按钮，
        # 评委在真实空间点「运行」拿到 400 后，前端就会弹出那颗按钮。
        if _is_real_org(org):
            raise HTTPException(400, REAL_ORG_NO_DEMO_NOTICE)
        n = services.seed_demo(db, m)
        if n < 0:                      # 哨兵：该组织正在深采，锁没抢到（不阻塞请求线程）
            raise HTTPException(400, "该组织正在采集，请稍后重试")
        return {"ok": True, "demo": True, "new": n}
    if not zhihu_api.configured():
        if _is_real_org(org):
            raise HTTPException(400, REAL_ORG_NO_DEMO_NOTICE)
        raise HTTPException(400, "需配置 ZHIHU_ACCESS_SECRET 才能取真实知乎数据；可改用演示数据")
    # 全站共享 AI 额度闸门：本路由从前**没有任何 _need_quota**，services 侧只查组织配额。
    # 沙盒升 pro 后，匿名者可 demo-login → 循环打本路由无限烧主办方 Key，
    # llm_budget 计数会涨但这条路径从来不读它（2026-12-06 ast 全路由扫描坐实）。
    # 入口先挡一道；批量内部的剩余额度截断在 services 侧取 min(quota_left, global_llm_left)。
    _need_quota(db, org, 1)
    return services.start_run(mid, _cfg())


@api.post("/monitors/{mid}/deep-harvest")
def deep_harvest(mid: int, max_items: int = 200,
                 org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    """工业级全域深采：多维检索 → 高赞问题定位 → 官方分页深翻长文 → 并发分析 → 单事务落库。"""
    m = db.get(Monitor, mid)
    if not m or m.org_id != org.id:
        raise HTTPException(404, "监控不存在")
    if not zhihu_api.configured():
        raise HTTPException(400, "需配置 ZHIHU_ACCESS_SECRET 才能全域深采真实知乎数据")
    _need_quota(db, org, 1)
    return services.start_deep_harvest(mid, _cfg(), max_items=max(1, min(500, int(max_items))))


@api.get("/monitors/{mid}/run-status")
def run_status(mid: int, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    m = db.get(Monitor, mid)
    if not m or m.org_id != org.id:
        raise HTTPException(404, "监控不存在")
    return services.run_status(mid)


def _need_quota(db: Session, org: Organization, cost: int = 1):
    """核心 AI 接口统一配额闸门：真实 LLM 调用一律计量，超额 402。
    演示分支（demo=True，零 LLM 成本）不计量。cost 按该接口的 LLM 调用次数计。

    **两道闸门，缺一不可**：
    ① 按组织的订阅配额（商业模型：free 200 / pro 5000 / enterprise 100000）；
    ② 全站月度预算（成本闸门：llm_budget 表，不随沙盒清理归零）。
    只有 ① 时，匿名者换一套演示沙盒就能把已用量洗掉、无限白嫖主办方的付费 Key。
    """
    if services.quota_left(db, org) < cost:
        raise HTTPException(402, "本月 AI 分析配额已用尽，请升级套餐")
    if services.global_llm_left(db) < cost:
        raise HTTPException(402, "本站本月共享 AI 体验额度已用尽，请稍后再试；"
                                 "或自行部署并配置自己的 LLM_API_KEY 继续体验")


@api.post("/hot-radar")
def hot_radar(demo: bool = False, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    if demo:
        # 真实空间拒绝演示 spike 告警：dashboard 的「🔥 热榜雷达」在报错文案命中
        # /ZHIHU_ACCESS_SECRET|配置/ 时会静默补发 ?demo=true，把虚构告警塞进真实组织，
        # 与落地页「真实快照不含预置告警」的承诺直接冲突。
        if _is_real_org(org):
            raise HTTPException(400, REAL_ORG_NO_DEMO_NOTICE)
        n = services.seed_hot_demo(db, org)
        return {"ok": True, "demo": True, "scanned": 0, "hits": n}
    with services._org_lock(org.id):      # 闸门→调用→记账整段串行，堵并发超卖
        _need_quota(db, org, 1)
        r = services.hot_radar(db, org, _cfg())
        if not r.get("ok"):
            raise HTTPException(400, r.get("reason", "扫描失败"))
        services.record_usage(db, org.id, "mention_analysis", 1)
    return r


def _hot_row(t: HotTopic, op_budget: Optional[int] = None) -> dict:
    """op_budget=None → 完整观点全文（单话题详情用）；否则按预算做 lean 投影。
    opinion_count 恒为**全量真值**，与实际返回条数脱钩，前端据此判断要不要回拉。"""
    ops = t.opinions or []
    # V14 观点级溯源：真实热榜的观点自带接口 ContentToken（纯数字 external_id），按它逐条判；
    # 虚构观点没有 external_id，唯一可靠判据是**话题本身**的 is_demo。
    # 不 stamp 的话前端拿不到键，三态徽标只能不渲染，等于白补白名单。
    ops = [{**o, "is_demo": (Q.is_demo_row(o) if o.get("external_id") else bool(t.is_demo))}
           for o in ops]
    # 全文分支也补 content_chars/truncated=False：前端把摘要与全文合并渲染时，
    # 缺这两个键会让摘要里的 truncated=True 残留，每次渲染都重复回拉一次详情。
    shown = ([{**o, "content_chars": len(o.get("content") or ""), "truncated": False} for o in ops]
             if op_budget is None else [_lean_opinion(o) for o in ops[:op_budget]])
    # 缺失 ≠ 0：官方 hot_list 实测只返回 Title/Url/ThumbnailUrl/Summary，**没有热度字段**，
    # 落库的 heat=0 是「接口没给」而不是「热度为零」；极化度由观点算出，没有观点就没有极化度。
    # 原来把 0.0 直接投影出去，前端 polBadge 落到最后一档，每条真实热榜都显示一枚
    # **绿色正向**「共识为主 0%」徽标 —— 用缺失数据断言结论。这里一律投影 None，由 UI 标「未提供」。
    heat = t.heat if (t.is_demo or t.heat) else None
    # polarization 现在可空（真实 hot_list 不返回极化度）：**有观点也不代表有极化度**，
    # 直接 round(None, 3) 会 TypeError 把整个热榜页打成 500。
    pol = round(t.polarization, 3) if (ops and t.polarization is not None) else None
    return {"id": t.id, "title": t.title, "category": t.category, "heat": heat,
            "polarization": pol, "summary": t.summary, "url": t.url,
            "related_brands": t.related_brands or [], "is_demo": t.is_demo,
            "opinions": shown, "opinion_count": len(ops),
            "opinions_truncated": len(shown) < len(ops)}


@api.get("/hot-topics")
def hot_topics_list(category: str = "", q: str = "", limit: int = 20, offset: int = 0,
                    org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """热榜广场：按领域/关键词过滤，热度倒序，分页返回（话题上百个时不整表渲染）。
    未配置官方接口且库内为空时回退演示话题（明确标注）。"""
    seeded = False
    # 真实语料组织**绝不注入演示话题**：那条组织里每一条都必须是官方接口采集结果。
    # 从前这里对任何组织（含 realcorpus-*）都灌 100 条虚构话题，虽带 notice，
    # 但等于把虚构内容混进标着「真实采集」的空间，模糊了两条通道的边界。
    is_real_org = _is_real_org(org)
    n = db.execute(select(func.count(HotTopic.id)).where(HotTopic.org_id == org.id)).scalar() or 0
    if n == 0 and not zhihu_api.configured() and not is_real_org:
        # 「查数 → 灌演示」必须持组织锁：HotTopic 无 (org_id,title) 唯一约束，
        # 并发首屏各自 count=0 会把 100 个话题灌成 200/300 条（与 seed_demo 同一把锁、同 2s 超时）。
        lock = services._org_lock(org.id)
        if lock.acquire(timeout=2):
            try:
                # 拿到锁后重查：等锁期间别人可能已灌好，不重查就还是重复插
                if (db.execute(select(func.count(HotTopic.id)).where(HotTopic.org_id == org.id)).scalar() or 0) == 0:
                    seed_corpus.seed_hot_topics(db, org); db.commit(); seeded = True
            finally:
                lock.release()
        # 抢不到锁（该组织正在深采/灌数）不 500：本次按现状返回，下一次请求即可看到数据
    conds = [HotTopic.org_id == org.id]
    if category:
        conds.append(HotTopic.category == category)
    if q.strip():
        # autoescape：q 里的 % / _ 是用户字面量，不是通配符（搜「15%」不该命中「150」）
        conds.append(HotTopic.title.contains(q.strip(), autoescape=True))
    lim, off = _page(limit, offset, 100)
    total = db.execute(select(func.count(HotTopic.id)).where(*conds)).scalar() or 0
    rows = db.execute(select(HotTopic).where(*conds)
                      # 真实 hot_list 不返回热度 → heat 全 NULL，DESC 下全并列；
                      # 补 id 兜底，保持接口返回的榜单顺序，不让分页在并列里随机漂。
                      .order_by(desc(HotTopic.heat), HotTopic.id).limit(lim).offset(off)).scalars().all()
    # 只取分类列（原来为拿分类第二次整表加载 HotTopic，含 opinions 长文 JSON）
    real_cats = {c for (c,) in db.execute(select(HotTopic.category).where(HotTopic.org_id == org.id).distinct())}
    # 只列**本组织真有话题**的分类。原来无条件铺开 7 个演示分类常量，
    # 真实语料组织（只有「知乎热榜」一类）点任何一个都是「没有匹配的话题」——
    # 7 个永远点不出东西的死按钮，用户 2026-12-06 实拍指出。保留常量顺序，但按实有过滤。
    cats = [c for c in seed_corpus.HOT_CATEGORIES if c in real_cats]
    cats += sorted(x for x in real_cats if x and x not in cats)
    # 一次 distinct 拿到「有没有虚构 / 有没有真实」，避免为两个布尔各查一遍。
    _flags = {bool(f) for (f,) in db.execute(select(HotTopic.is_demo).where(HotTopic.org_id == org.id).distinct())}
    has_demo = True in _flags
    # 热榜走 hot_list + question_answers，**不是** zhihu_search：
    # 套 serve_notice 会把品牌语料的接口名印成热榜的来源声明（评委实拍指出）。
    _notice = seed_corpus.serve_hot_notice(1 if has_demo else 0, 1 if False in _flags else 0) if total else ""
    if is_real_org and total == 0 and not zhihu_api.configured():
        _notice = REAL_ORG_NO_DEMO_NOTICE
    return {"items": [_hot_row(t, _op_budget(lim)) for t in rows], "total": total, "limit": lim, "offset": off,
            # seeded_demo 的语义是「本次灌进去的是**虚构**话题」。换源后自动灌的是真实 hot_list，
            # 只看「本次有没有灌」会把真实榜单报成 seeded_demo=True，前端据此挂虚构灰标。
            "categories": cats, "seeded_demo": bool(seeded and has_demo),
            "zhihu_configured": zhihu_api.configured(),
            "notice": _notice}


@api.get("/hot-topics/{tid:int}")
def hot_topic_detail(tid: int, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """单话题完整详情（全量观点全文）：列表在大 limit 下削了观点深度，前端按话题回拉这里补全。

    路径参数带 :int 转换器，`/hot-topics/refresh` 这类字面段不会被它吞掉。
    租户隔离：org_id 不匹配一律 404，不泄露他租户话题是否存在。
    """
    t = db.get(HotTopic, tid)
    if not t or t.org_id != org.id:
        raise HTTPException(404, "话题不存在")
    return _hot_row(t)


@api.post("/hot-topics/refresh")
def hot_topics_refresh(org: Organization = Depends(require_role("owner", "admin")),
                       db: Session = Depends(get_db)):
    """刷新热榜：配置了官方 Access Secret 就取真实 hot_list(30)（真实 url），否则回退演示预置。

    **真实语料空间例外**：未配密钥时不灌演示话题，返回空态 + 说明。
    从前这里没有守卫，而 GET /hot-topics 的空态 notice 恰好把评委指向这颗按钮 ——
    评委照做点一下，100 条虚构话题就落进了标着「条条真实原帖链接」的空间。
    """
    if zhihu_api.configured():
        try:
            items = zhihu_api.hot_list(30)
        except zhihu_api.ZhihuError as e:
            raise HTTPException(400, f"官方热榜获取失败：{e}")
        db.execute(delete(HotTopic).where(HotTopic.org_id == org.id))
        rows, seen = [], set()
        for it in items:
            title = (it.get("Title") or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            _h = it.get("Heat") or it.get("HeatScore")
            rows.append(HotTopic(org_id=org.id, title=title[:400], category="知乎热榜",
                                 # 缺失 ≠ 0：实测 hot_list 只返回 Title/Url/ThumbnailUrl/Summary，
                                 # 没有热度、也没有极化度。从前写 0 / 0.0，等于把「接口没说」
                                 # 冒充成「热度为零 / 完全共识」，已改为 NULL → UI 印「未返回」。
                                 heat=(int(_h) if _h is not None else None),
                                 polarization=None,
                                 summary=services._strip(it.get("Summary") or it.get("Excerpt") or ""),
                                 url=it.get("Url") or None, related_brands=[], opinions=[], is_demo=False))
        db.add_all(rows); db.commit()
        return {"ok": True, "demo": False, "count": len(rows)}
    if _is_real_org(org):
        # 真实空间宁可为空，也绝不灌虚构话题。ok=True + count=0，前端按空态渲染。
        return {"ok": True, "demo": False, "count": 0, "real_org": True,
                "notice": REAL_ORG_NO_DEMO_NOTICE}
    # 与 GET /hot-topics 的自动灌数取同一把组织锁：否则「删演示 → 重灌」会被首屏插队灌成双份
    lock = services._org_lock(org.id)
    if not lock.acquire(timeout=2):
        raise HTTPException(400, "该组织正在采集，请稍后重试")
    try:
        # 删除条件必须与重灌来源同口径。从前只删 is_demo==True，换源后重灌的是**真实**话题
        # （is_demo=False），一条都删不掉 → 每点一次刷新净增 30 条（30→60→90…），
        # 而 HotTopic 没有 (org_id,title) 唯一约束兜底。与上面真实分支同口径：整组织清空再灌。
        db.execute(delete(HotTopic).where(HotTopic.org_id == org.id))
        n = seed_corpus.seed_hot_topics(db, org)
        db.commit()
    finally:
        lock.release()
    # 未配密钥的演示沙盒：灌**随包语料**。换源后随包热榜是真实 hot_list，
    # demo/notice 必须按实际灌进去的来源算，不能一律写 demo=True + 虚构声明。
    _demo_hot = not seed_corpus.load_real_hot().get("topics")
    return {"ok": True, "demo": _demo_hot, "count": n,
            "notice": seed_corpus.serve_hot_notice(1 if _demo_hot else 0, 0 if _demo_hot else 1)}


# ---------------- 深度情报中心（危机事件 / 竞品 Battlecard / VOC / KOL，全部由 mentions 动态聚合） ----------------
@api.get("/intelligence/events")
def intel_events(monitor_id: Optional[int] = None, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """危机事件：top_quotes 只留 3 条摘要（原文前缀 200 字），timeline/topics/统计口径全不动。
    前端 openEvidence 见 truncated 就回拉 /mentions/{mention_id} 取逐字全文。"""
    d = intelligence.crisis_events(db, org, monitor_id)
    for e in d.get("events") or []:
        e["top_quotes"] = [_brief_ev(q, 200) for q in (e.get("top_quotes") or [])[:3]]
    return d


class EventStatusBody(BaseModel):
    status: str
    note: str = ""


@api.post("/intelligence/events/{key}/status")
def intel_event_status(key: str, b: EventStatusBody,
                       org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    r = intelligence.set_event_status(db, org, key, b.status, b.note)
    if not r.get("ok"):
        raise HTTPException(400, r.get("reason", "状态非法"))
    return r


@api.get("/intelligence/battlecard")
def intel_battlecard(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    return intelligence.battlecard(db, org)


@api.get("/intelligence/voc")
def intel_voc(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """VOC 研发矿山：repro / samples / quote 全部走原文前缀 180 字摘要。
    排序、count、severity_score、models、firmwares 一律不动（缺陷单的可执行性靠这些字段）。
    samples 切掉首条：域层 samples = ordered[:3]，其首条与 repro 是同一条，重复渲染纯占体积。"""
    d = intelligence.voc(db, org)
    for df in d.get("defects") or []:
        df["repro"] = _brief_ev(df.get("repro") or {}, 180)
        df["samples"] = [_brief_ev(s, 180) for s in (df.get("samples") or [])[1:4]]
    for r in d.get("requests") or []:
        r["quote"] = _brief_ev(r.get("quote") or {}, 180)
    return d


@api.get("/intelligence/voc/export")
def intel_voc_export(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    return PlainTextResponse(intelligence.voc_markdown(db, org), media_type="text/markdown; charset=utf-8")


@api.get("/intelligence/kols")
def intel_kols(limit: int = 20, offset: int = 0, list_limit: int = 20,
               org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """KOL 档案库：默认按影响力 Top 20 分页，三张名单各取 Top list_limit。

    关键点：intelligence.kols 的 lists 与 kols 是**同一批 dict 引用**，只截 kols 根本瘦不下来
    （实测大疆 239 位答主的 top_mention 合计 618,783 B、飞书 737,956 B），两边都必须投影，
    且必须浅拷贝——原地改会污染域层对象，导出与 HTML 战报的逐字接地跟着一起崩。
    counts / total_authors / kols_total 保持全量真值；list_totals / list_shown 如实标注截断。
    """
    d = intelligence.kols(db, org)
    limit, offset = _page(limit, offset, 500)
    list_limit, _ = _page(list_limit, 0, 500)
    all_kols = sorted(d.get("kols") or [], key=lambda k: -(k.get("influence") or 0))
    d["kols_total"] = len(all_kols)
    d["kols"] = [_brief_kol(k) for k in all_kols[offset:offset + limit]]
    lists = d.get("lists") or {}
    d["list_totals"] = {key: len(arr or []) for key, arr in lists.items()}
    # intelligence 已按 -influence 排好序，直接切片即 Top list_limit
    d["lists"] = {key: [_brief_kol(k) for k in (arr or [])[:list_limit]] for key, arr in lists.items()}
    d["list_shown"] = {key: len(arr) for key, arr in d["lists"].items()}
    d["limit"] = limit; d["offset"] = offset; d["list_limit"] = list_limit
    return d


def _brief_kol(k: dict) -> dict:
    tm = _brief_ev(k.get("top_mention") or {}, 140)
    # 证据数组只保留 authTip 实际消费的量：前 3 条 × 前 60 字（仍是原文连续子串，不改写）。
    # 72 张卡各带完整证据数组要多出 ~17 KB，把 KOL 默认响应顶到 113 KB、撞穿 96 KB 闸门。
    # 完整证据在 GET /mentions/{id} 与 Markdown 导出里一条不少。
    ev = tm.get("ad_evidence")
    if isinstance(ev, list):
        tm["ad_evidence"] = [str(x)[:60] for x in ev[:3] if x]
    return {**k, "top_mention": tm}


@api.get("/intelligence/kols/export")
def intel_kols_export(list: str = "all", org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    return PlainTextResponse(intelligence.kol_markdown(db, org, list), media_type="text/markdown; charset=utf-8")


# ---------------- 品牌情报副驾驶（全库溯源 RAG） ----------------
class AskBody(BaseModel):
    question: str


@api.post("/copilot/ask")
def copilot_ask(b: AskBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    """全库溯源 RAG。与其余计费 LLM 端点一致收紧为 owner/admin（member 不得消耗全组织配额）。"""
    q = (b.question or "").strip()
    if not q:
        raise HTTPException(400, "问题不能为空")
    cfg = _cfg()
    with _quota_lock(org, cfg.enabled):
        if cfg.enabled:
            _need_quota(db, org, 1)
        r = copilot.ask(db, org, q[:500], cfg)
        if cfg.enabled and r.get("mode") == "llm":
            services.record_usage(db, org.id, "mention_analysis", 1)
    return r


class DiveBody(BaseModel):
    question_url: str = ""
    demo: bool = False


@api.post("/deep-dive")
def deep_dive(b: DiveBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    if b.demo:
        return services.deep_dive_demo()
    if "zhihu.com/question/" not in b.question_url:
        raise HTTPException(400, "请提供知乎问题链接（zhihu.com/question/...）")
    with services._org_lock(org.id):
        _need_quota(db, org, 1)
        r = services.deep_dive(b.question_url.strip(), _cfg())
        if not r.get("ok"):
            raise HTTPException(400, r.get("reason", "深挖失败"))
        services.record_usage(db, org.id, "mention_analysis", 1)
    return r


@api.post("/opportunity-radar")
def opportunity_radar(demo: bool = False, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    if demo:
        r = services.opportunity_demo()
        r["opportunities"] = growth.enrich(r.get("opportunities", []), db, org)
        return r
    with services._org_lock(org.id):
        _need_quota(db, org, 1)
        r = services.opportunity_radar(db, org, _cfg())
        if not r.get("ok"):
            raise HTTPException(400, r.get("reason", "扫描失败"))
        services.record_usage(db, org.id, "mention_analysis", 1)
    r["opportunities"] = growth.enrich(r.get("opportunities", []), db, org)   # 纯打分，锁外做
    return r


class OppDraftBody(BaseModel):
    title: str = ""
    angle: str = ""
    outline: list = []
    url: str = ""
    demo: bool = False


@api.post("/opportunity-radar/draft")
def opportunity_draft(b: OppDraftBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    """机会雷达直出 400–600 字知乎专业长文回答，可一键送入红蓝沙盘压测。"""
    opp = {"title": b.title, "angle": b.angle, "outline": b.outline, "url": b.url}
    if not (b.title or "").strip():
        raise HTTPException(400, "缺少机会标题")
    cfg = _cfg()
    metered = cfg.enabled and not b.demo
    with _quota_lock(org, metered):
        if metered:
            _need_quota(db, org, 1)
        r = growth.draft_answer(db, org, opp, cfg if not b.demo else LLMConfig(api_key=""))
        if metered and not r.get("demo"):
            services.record_usage(db, org.id, "mention_analysis", 1)
    return r


class RedTeamBody(BaseModel):
    draft: str = ""
    facts: str = ""
    demo: bool = False
    intensity: str = "normal"


@api.post("/pr-redteam")
def pr_redteam(b: RedTeamBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    if b.demo:
        # 第四条虚构写入口（2026-12-06 对抗审查补漏）：前端在无大模型 Key 时会静默补发 demo=true，
        # 真实语料空间因此会被写入一条凭空的「大疆承认固件缺陷并全额理赔」压测战绩，
        # 且压测历史表没有演示标记，刷新后与真实 LLM 压测记录同形。必须在这里挡住。
        if _is_real_org(org):
            raise HTTPException(400, REAL_ORG_NO_DEMO_NOTICE)
        r = services.pr_redteam_demo(b.intensity)
        r["intensity"] = b.intensity if b.intensity in services._INTENSITY else "normal"
        r["intensity_label"] = services.intensity_conf(r["intensity"])["label"]
        run = ammo.save_run(db, org, b.draft or r.get("rewrite", ""), r["intensity"], r)
        r["run_id"] = run.id
        return r
    with services._org_lock(org.id):
        _need_quota(db, org, 7)      # 真二轮：3 红队 R1 + 1 蓝队 + 3 红队 R2 = 7 次 LLM 调用
        r = services.pr_redteam(db, org, b.draft, _cfg(), b.facts, intensity=b.intensity)
        if not r.get("ok"):
            raise HTTPException(400, r.get("reason", "压测失败"))
        services.record_usage(db, org.id, "mention_analysis", 7)
    run = ammo.save_run(db, org, b.draft, r.get("intensity", "normal"), r)
    r["run_id"] = run.id
    return r


class RunIdBody(BaseModel):
    run_id: int
    statement: str = ""
    demo: bool = False


def _own_run(db: Session, org: Organization, run_id: int):
    run = db.get(RedTeamRun, run_id)
    if not run or run.org_id != org.id:
        raise HTTPException(404, "压测记录不存在")
    return run


@api.post("/pr-redteam/round3")
def pr_redteam_round3(b: RunIdBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    """Round 3 精准补刀：只针对 Round 2 未服气的红队画像定向改写 + 真实复测。"""
    run = _own_run(db, org, b.run_id)
    cfg = _cfg()
    with _quota_lock(org, cfg.enabled):
        if cfg.enabled:
            _need_quota(db, org, 4)
        r = ammo.round3(db, org, run, cfg)
        if not r.get("ok"):
            raise HTTPException(400, r.get("reason", "补刀失败"))
        if cfg.enabled and not r.get("demo"):
            services.record_usage(db, org.id, "mention_analysis", 4)
    return r


@api.post("/pr-redteam/ammo-pack")
def pr_redteam_ammo(b: RunIdBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    """四渠道公关实战弹药包：知乎长文 / 微博速报 / 客服 SOP / 四部门 72h 排期。"""
    run = _own_run(db, org, b.run_id) if b.run_id else None
    statement = (b.statement or "").strip() or ((run.result_json or {}).get("rewrite", "") if run else "")
    if not statement:
        raise HTTPException(400, "缺少压测通过的终版声明")
    cfg = _cfg()
    with _quota_lock(org, cfg.enabled):
        if cfg.enabled:
            _need_quota(db, org, 1)
        r = ammo.ammo_pack(db, org, statement, cfg, run)
        if cfg.enabled and not r.get("demo"):
            services.record_usage(db, org.id, "mention_analysis", 1)
    return r


@api.get("/pr-redteam/history")
def pr_redteam_history(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    return ammo.history(db, org)


@api.get("/pr-redteam/{run_id:int}")
def pr_redteam_get(run_id: int, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """取回某一轮压测的**完整**结果，用于从历史存档重开剧场。

    为什么必须有这个口：一轮真实压测是 7 次大模型调用。前端切页时异步守卫会丢弃
    过期响应（那是对的，不能往卸载的容器里写），但**服务端已经落库**——
    没有这个口，用户切一下页就永久看不到自己刚花钱跑出来的结果，
    历史表又只有摘要，等于结果凭空消失。_own_run 保证跨组织取不到。
    """
    run = _own_run(db, org, run_id)
    r = dict(run.result_json or {})
    r["run_id"] = run.id
    r.setdefault("intensity", run.intensity)
    r["intensity_label"] = services.intensity_conf(run.intensity)["label"]
    r["draft"] = run.draft or ""
    r["created_at"] = run.created_at.isoformat() if run.created_at else None
    return r


@api.get("/quota")
def quota(org: Organization = Depends(current_org)):
    if not zhihu_api.configured():
        return {"configured": False, "items": []}
    try:
        # 不传 APIIDs：官方额度接口默认返回全部 9 个统一额度项。
        # 原来只查 zhihu_search/question_discovery/hot_list，漏掉了红队正在真实消耗的
        # knowledge（知识库）额度 —— 面板显示「一切正常」而事实卡已静默降级。
        return {"configured": True, "items": zhihu_api.quota()}
    except zhihu_api.ZhihuError as e:
        raise HTTPException(502, str(e))


# ---------------- 提及 ----------------
@api.get("/mentions")
def list_mentions(monitor_id: Optional[int] = None, sentiment: Optional[str] = None, risk: Optional[str] = None,
                  q: Optional[str] = None, min_chars: int = 0, limit: int = 20, offset: int = 0,
                  min_upvotes: int = -1, content_type: Optional[str] = None,
                  has_comments: Optional[bool] = None, org_account: Optional[bool] = None,
                  quality_only: bool = False, sort: str = "upvotes", demo: Optional[bool] = None,
                  org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """提及列表。V13 新增质量筛选：min_upvotes / content_type / has_comments / org_account /
    quality_only（「只看高质量」一键预设）/ sort。V14 再加 demo 三态来源筛选。

    机构号是**可选标签不是默认过滤** —— 品牌官方号的正式回应本身就是高价值舆情信号
    （随包 105 条证据实测：在 ≥500 字基线上再硬删机构号会丢 406 赞 = 门槛内 16.6% / 全量 15.8%；
     `scripts/recheck_evidence.py` 可零额度复算。早期文档的「20.6%」是两个门槛的合计损失，已更正归因）。
    """
    stmt = select(Mention).where(Mention.org_id == org.id)
    if monitor_id:
        stmt = stmt.where(Mention.monitor_id == monitor_id)
    if sentiment:
        stmt = stmt.where(Mention.sentiment == sentiment)
    if risk:
        stmt = stmt.where(Mention.risk_level == risk)
    if q:
        stmt = stmt.where(Mention.content.contains(q, autoescape=True))   # % / _ 按字面量搜，不当通配符
    if min_chars > 0:
        # 「只看长文」入口：length() 对 TEXT 按字符计（SQLite/PG 同口径，中文友好）。
        # 过滤进 stmt → total 与 items 同口径；排序/limit≤100/offset 分页语义逐字不变。
        stmt = stmt.where(func.length(Mention.content) >= min_chars)
    if min_upvotes >= 0:
        # 缺失赞同（NULL）在 SQL 比较里天然不满足 >=，正是想要的：未知不能冒充达标
        stmt = stmt.where(Mention.upvotes >= min_upvotes)
    if content_type:
        stmt = stmt.where(Mention.content_type == content_type)
    if has_comments is not None:
        stmt = stmt.where(Mention.comment_count > 0 if has_comments else Mention.comment_count == 0)
    if org_account is not None:
        stmt = stmt.where(Mention.is_org_account == org_account)
    if quality_only:
        stmt = stmt.where(Mention.quality_pass == True)  # noqa: E712
    if demo is not None:
        # V14 来源筛选：三态（不传=全部 / true=只看离线演示 / false=只看真实采集）。
        # 过滤进 stmt → total 与 items 同口径，与上面所有筛选一致。
        stmt = stmt.where(Q.demo_sql(Mention.external_id) if demo else ~Q.demo_sql(Mention.external_id))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    # limit/offset 必须走 _page 钳制：只 min(limit,100) 挡不住负数，
    # 而 SQLite 的「LIMIT 为负 = 无上限」会让 ?limit=-1 一次拉全表（实测 460 KB，击穿 120 KB 目标）。
    lim, off = _page(limit, offset, 100)
    # 排序白名单：绝不把用户字符串拼进 order_by。赞同缺失排最后（NULLS LAST 语义由 is_null 前置键实现）
    order = {
        "upvotes": [Mention.upvotes.is_(None), desc(Mention.upvotes)],
        "chars": [desc(func.length(Mention.content))],
        "comments": [desc(Mention.comment_count)],
        "newest": [Mention.published_at.is_(None), desc(Mention.published_at)],
        "risk": [desc(Mention.sentiment_score)],
    }.get(sort, [Mention.upvotes.is_(None), desc(Mention.upvotes)])
    ms = db.execute(stmt.order_by(*order, Mention.id).limit(lim).offset(off)).scalars().all()
    # 列表卡片只吃摘要：正文截到 max(400, min_chars)。上限跟着 min_chars 走是必须的——
    # 「只看长文」的过滤契约要仍可观测（min_chars=1000 时返回的正文长度必须仍 >= 1000），
    # 一刀切 400 会让这条契约在响应里失效。全文与全量评论一律走 GET /mentions/{mid}。
    cap = max(400, int(min_chars or 0))
    items = [_mention_brief(m, cap) for m in ms]
    # V14 溯源声明：**按本组织**判据，不引全局比例。
    # 实测每个组织今天要么全演示要么全真实（混合组织数 0），所以真实语料组织绝不能被挂上演示声明。
    demo_total = db.execute(select(func.count()).select_from(
        select(Mention.id).where(Mention.org_id == org.id, Q.demo_sql(Mention.external_id)).subquery())).scalar_one()
    page_demo = sum(1 for it in items if it.get("is_demo"))
    # 提及明细跨空间：品牌长文来自 zhihu_search（全文），热榜观点来自 question_answers（摘要，
    # is_summary=True 是库里唯一的判别位——品牌语料实测 0 条摘要）。只吐一句 zhihu_search
    # 等于对热榜那些条作错误的接口来源声明，故按库里实有的三类分别聚合。
    _real = select(Mention.id).where(Mention.org_id == org.id, ~Q.demo_sql(Mention.external_id)).subquery()
    real_total = db.execute(select(func.count()).select_from(_real)).scalar_one()
    hot_real = db.execute(select(func.count()).select_from(
        select(Mention.id).where(Mention.org_id == org.id, ~Q.demo_sql(Mention.external_id),
                                 Mention.is_summary == True).subquery())).scalar_one()  # noqa: E712
    notice = seed_corpus.mentions_notice(
        # 声明必须描述**本次响应里真有什么**：混合组织下 ?demo=true 只剩虚构行，
        # 此时再印一句「全部条目来自 zhihu_search 官方接口」就是对评委说假话。
        demo_total if demo is not False else 0,
        (real_total - hot_real) if demo is not True else 0,
        hot_real if demo is not True else 0,
    ) if total else ""
    return {"total": total, "items": items, "notice": notice,
            "demo_total": demo_total, "page_demo": page_demo}


def _mention_brief(m: Mention, cap: int) -> dict:
    """列表投影：正文取原文前缀，评论楼清空但**键保留**（前端按 comment_count>0 决定是否回拉）。
    question / author_meta 保持真实内容——问题标题与答主卡是列表页的下钻入口，清空就成死链。"""
    d = _mention(m)
    src = d.get("content") or ""
    d["content"] = src[:cap]
    d["content_chars"] = len(src)
    d["truncated"] = len(src) > cap
    d["comments"] = []
    return d


def _mention(m: Mention):
    content = m.content or ""
    return {"id": m.id, "monitor_id": m.monitor_id, "title": m.title, "content": content, "author": m.author,
            "upvotes": m.upvotes, "url": m.url, "sentiment": m.sentiment, "sentiment_score": m.sentiment_score,
            "risk_level": m.risk_level, "risk_reason": m.risk_reason, "topics": m.topics, "is_competitor": m.is_competitor,
            "matched_brand": m.matched_brand, "authenticity": m.authenticity, "analyzed": m.analyzed, "created_at": m.created_at.isoformat(),
            # 发布时间必须单独给：真实语料是十年历史快照，created_at 是**本次装载时刻**。
            # 只给 created_at，前端会把 2019 年的帖子显示成「今天」，趋势线也会假报成单日尖峰。
            "published_at": (m.published_at.isoformat() if m.published_at else None),
            # V20 真实性判定的可复核依据（additive）：比例 + 原文逐字证据 + 「含推广成分」软标。
            # 老数据 ad_ratio 为 NULL → 前端不渲染比例块，**绝不显示 0%**（0.0 才是「一条推广都没有」）。
            "ad_ratio": getattr(m, "ad_ratio", None),
            "ad_evidence": getattr(m, "ad_evidence", None) or [],
            "has_ad_component": bool(getattr(m, "has_ad_component", False)),
            "authenticity_reason": getattr(m, "authenticity_reason", None),
            # event_key 供前端「问题视图」下钻（/questions/{event_key}），一问多答的聚合键
            "event_key": m.event_key,
            # 全文口径也带上 content_chars/truncated：前端 fetchFullMention 用 {...摘要, ...全文} 合并，
            # 全文若缺 truncated 键，摘要里的 True 会残留下来，每次渲染都重复回拉一次全文。
            "content_chars": len(content), "truncated": False,
            # V11 知乎结构化承载（additive）：schema 并行加列，getattr 防御式读法——
            # 列尚未落地 / 老数据为 NULL 时优雅降级为空值，前端按空值隐藏对应区块，不出空壳卡片。
            "comments": getattr(m, "comments", None) or [],
            "author_meta": getattr(m, "author_meta", None) or {},
            "question": getattr(m, "question", None) or {},
            # 缺失 ≠ 0：接口没返回收藏数 / 评论数时保持 NULL，前端印「未返回」。
            # 从前 `or 0` 把「接口没说」压成 0，真实热榜观点（question_answers 无这两个字段）
            # 会显示「评论 0 · 收藏 0」，读起来像「真的没人互动」。
            "collections": getattr(m, "collections", None),
            "comment_count": getattr(m, "comment_count", None),
            # V13 真实质量信号（additive，老数据为 NULL → 前端标「未记录」而不是 0）
            "content_type": getattr(m, "content_type", None),
            "authority_level": getattr(m, "authority_level", None),
            "author_badge_text": getattr(m, "author_badge_text", None),
            "ranking_score": getattr(m, "ranking_score", None),
            "is_org_account": bool(getattr(m, "is_org_account", False)),
            "is_summary": bool(getattr(m, "is_summary", False)),
            "quality_pass": bool(getattr(m, "quality_pass", False)),
            # V14 溯源：这一行是真实采集还是离线虚构。派生判据见 quality.is_demo_row，
            # 一处补键覆盖 6 个端点（列表/详情/retry/一问多答/答主画像/仪表盘）。
            "is_demo": Q.is_demo_row(m)}


@api.get("/mentions/{mid}")
def get_mention(mid: int, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    m = db.get(Mention, mid)
    if not m or m.org_id != org.id:
        raise HTTPException(404, "提及不存在")
    return _mention(m)


@api.post("/mentions/{mid}/retry")
def retry_mention(mid: int, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    m = db.get(Mention, mid)
    if not m or m.org_id != org.id:
        raise HTTPException(404, "提及不存在")
    # 同 run_monitor：本路由从前也绕过了全站预算闸门，只有 services 的组织配额。
    _need_quota(db, org, 1)
    r = services.retry_mention(db, m, _cfg())
    if not r.get("ok"):
        raise HTTPException(400, r.get("reason", "重试失败"))
    return _mention(m)


# ---------------- 知乎问题 / 答主聚合视图（V11 结构化承载，只读） ----------------
def _int0(v) -> int:
    """JSON/可空列的防御式取整：None/坏类型一律归 0，聚合口径绝不因脏数据 500。"""
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _sentiment_dist(ms: list) -> dict:
    """情感分布：与 dashboard 同口径，三键恒在（预置零值）。"""
    d = {"positive": 0, "negative": 0, "neutral": 0}
    for m in ms:
        d[m.sentiment] = d.get(m.sentiment, 0) + 1
    return d


def _rank_by_upvotes(ms: list) -> list:
    """赞数倒序（None 按 0）；稳定排序，同赞保持入库序。"""
    return sorted(ms, key=lambda m: -_int0(m.upvotes))


@api.get("/questions/{event_key}")
def question_view(event_key: str, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """「知乎问题」视图：同一 event_key 的提及聚成一问多答。
    问题栏取簇内第一条非空 question（按赞数序），没有则由 event_key 生成标题；
    回答按赞数倒序 Top 20，answer_count/total_upvotes/sentiment 统计全簇。
    只读 + 租户隔离：本租户无该事件 → 404（不泄露他租户事件是否存在）。"""
    key = (event_key or "").strip()
    if not key:
        raise HTTPException(404, "问题不存在")
    ms = db.execute(select(Mention).where(Mention.org_id == org.id, Mention.event_key == key)).scalars().all()
    if not ms:
        raise HTTPException(404, "问题不存在")
    ranked = _rank_by_upvotes(ms)
    question: dict = {}
    for m in ranked:
        q = getattr(m, "question", None)     # 防御式：schema 加列谁先落地都不崩
        if isinstance(q, dict) and q:
            question = dict(q)
            break
    if not str(question.get("title") or "").strip():
        label = re.sub(r"^evt_(auto_)?", "", key).replace("_", " ").strip() or key
        question["title"] = f"如何看待「{label}」？"
    return {"event_key": key, "question": question,
            "answer_count": len(ms), "total_upvotes": sum(_int0(m.upvotes) for m in ms),
            "followers": _int0(question.get("followers")), "views": _int0(question.get("views")),
            "answers": [_mention(m) for m in ranked[:20]], "sentiment": _sentiment_dist(ms)}


@api.get("/authors/{name}")
def author_view(name: str, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """答主画像：本租户内该作者全部提及 + 聚合（author_meta 取最新一条非空，
    最新按 published_at 回落 created_at，与 dashboard「最新」同口径，不用 id）。
    name 为 URL 编码路径参数，中文/空格原样精确匹配；本租户无该作者 → 404。"""
    if not (name or "").strip():
        raise HTTPException(404, "答主不存在")
    ms = db.execute(select(Mention).where(Mention.org_id == org.id, Mention.author == name)).scalars().all()
    if not ms:
        raise HTTPException(404, "答主不存在")
    meta: dict = {}
    newest = sorted(ms, key=lambda m: (m.published_at or m.created_at or dt.datetime.min), reverse=True)
    for m in newest:
        am = getattr(m, "author_meta", None)
        if isinstance(am, dict) and am:
            meta = dict(am)
            break
    tc: Counter = Counter()
    for m in ms:
        for t in (m.topics or []):
            tc[t] += 1
    return {"author": name, "author_meta": meta, "mention_count": len(ms),
            "total_upvotes": sum(_int0(m.upvotes) for m in ms),
            "total_collections": sum(_int0(getattr(m, "collections", None)) for m in ms),
            "sentiment": _sentiment_dist(ms),
            "topics": [{"name": t, "count": c} for t, c in tc.most_common(8)],
            "mentions": [_mention(m) for m in _rank_by_upvotes(ms)[:20]]}


# ---------------- 告警 ----------------
@api.get("/alerts")
def list_alerts(status: Optional[str] = None, limit: int = 200, offset: int = 0,
                org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """告警分页：5 万条提及时高危告警可达数千条，全量返回会撑爆 JSON 与 DOM。
    条目字段与 items 键名不变，只追加 total/limit/offset 供前端「加载更多」。"""
    limit, offset = _page(limit, offset, 500)
    stmt = select(Alert).where(Alert.org_id == org.id)
    if status:
        stmt = stmt.where(Alert.status == status)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    al = db.execute(stmt.order_by(desc(Alert.id)).limit(limit).offset(offset)).scalars().all()
    # V25n additive：告警此前只带 created_at（= 告警行生成/装载时刻），页面上没有任何
    # 事件时间，2020 年的快照负面读起来像此刻的告警。补原帖发布时间与溯源三态。
    # 一次 IN 查询批量取，避免逐条 N+1；取不到一律 None，绝不补造时间。
    mids = [a.mention_id for a in al if a.mention_id]
    mmap = {}
    if mids:
        for m in db.execute(select(Mention).where(Mention.id.in_(mids))).scalars():
            mmap[m.id] = m
    items = []
    # V25n：DateTime 列不带时区，SQLite 读回是 naive UTC。直接 isoformat() 不带偏移量，
    # 浏览器 new Date() 会按**本地时区**解析，于是 01:23 被印成 17:23（差 8 小时）。
    # 与 intelligence._aware 同一口径：naive 一律补 UTC，让前端自己换算。
    def _iso(d):
        if not d:
            return None
        return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).isoformat()
    for a in al:
        m = mmap.get(a.mention_id)
        items.append({"id": a.id, "mention_id": a.mention_id, "kind": a.kind, "severity": a.severity,
                      "message": a.message, "status": a.status, "created_at": _iso(a.created_at),
                      "published_at": _iso(m.published_at) if m else None,
                      "is_demo": (Q.is_demo_row(m) if m else None)})
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@api.post("/alerts/{aid}/{action}")
def alert_action(aid: int, action: str, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    a = db.get(Alert, aid)
    if not a or a.org_id != org.id:
        raise HTTPException(404, "告警不存在")
    if action not in ("ack", "resolve"):
        raise HTTPException(400, "未知操作")
    a.status = "ack" if action == "ack" else "resolved"; db.commit()
    return {"ok": True, "status": a.status}


# ---------------- 报告 ----------------
@api.get("/reports")
def list_reports(limit: int = 100, offset: int = 0, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """简报分页：每条都带完整 summary JSON（brief+high_risk+top_topics），生成越多越慢。"""
    limit, offset = _page(limit, offset, 200)
    stmt = select(Report).where(Report.org_id == org.id)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rs = db.execute(stmt.order_by(desc(Report.id)).limit(limit).offset(offset)).scalars().all()
    return {"items": [{"id": r.id, "title": r.title, "period": r.period, "created_at": r.created_at.isoformat(), "summary": r.summary} for r in rs],
            "total": total, "limit": limit, "offset": offset}


class ReportBody(BaseModel):
    monitor_id: Optional[int] = None


@api.post("/reports/generate")
def gen_report(b: ReportBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    if b.monitor_id:
        m = db.get(Monitor, b.monitor_id)
        if not m or m.org_id != org.id:
            raise HTTPException(404, "监控不存在")
    cfg = _cfg()
    with _quota_lock(org, cfg.enabled):
        if cfg.enabled:
            _need_quota(db, org, 1)
        r = services.generate_report(db, org, b.monitor_id, cfg)
        if cfg.enabled:
            services.record_usage(db, org.id, "mention_analysis", 1)
    return {"id": r.id, "title": r.title, "summary": r.summary}


@api.get("/reports/{rid}/export")
def export_report(rid: int, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    from fastapi.responses import PlainTextResponse
    rep = db.get(Report, rid)
    if not rep or rep.org_id != org.id:
        raise HTTPException(404, "报告不存在")
    return PlainTextResponse(services.report_markdown(rep), media_type="text/markdown; charset=utf-8")


@api.get("/reports/{rid}/export-html")
def export_report_html(rid: int, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """高管级深度战报：6 章节自包含 HTML（内联 CSS + @media print 分页），浏览器可直接打印/另存 PDF。"""
    rep = db.get(Report, rid)
    if not rep or rep.org_id != org.id:
        raise HTTPException(404, "报告不存在")
    intel = briefing.build_intel(db, org, rep)
    return HTMLResponse(briefing.render_report_html(rep, org, intel))


@api.get("/orgs/members")
def org_members(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    mems = db.execute(select(Membership).where(Membership.org_id == org.id)).scalars().all()
    return {"items": [{"user_id": m.user_id, "email": m.user.email, "name": m.user.name, "role": m.role} for m in mems]}


class WebhookBody(BaseModel):
    url: str = ""


@api.post("/orgs/webhook")
def set_webhook(b: WebhookBody, org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    url = b.url.strip()
    if url and not services.webhook_allowed(url):
        raise HTTPException(400, "仅支持飞书/企微/钉钉官方 HTTPS 机器人 Webhook（https + 官方域名）")
    org.webhook_url = url or None; db.commit()
    return {"ok": True, "configured": bool(org.webhook_url)}


@api.post("/orgs/webhook/test")
def test_webhook(org: Organization = Depends(require_role("owner", "admin")), db: Session = Depends(get_db)):
    if not org.webhook_url:
        raise HTTPException(400, "请先配置 Webhook URL")
    ok = services.fire_webhook(org, "测试告警：品牌口碑监控已接通实时推送（飞书/企微/钉钉）。", "high")
    return {"ok": ok}


# ---------------- 计费 ----------------
@api.get("/billing")
def billing(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    return {"plan": org.plan, "sub_status": org.sub_status, "plans": settings.PLANS,
            "usage": {"mentions": services.usage_this_month(db, org.id, "mention_analysis"),
                      "monitors": db.execute(select(func.count(Monitor.id)).where(Monitor.org_id == org.id)).scalar_one(),
                      "seats": db.execute(select(func.count(Membership.id)).where(Membership.org_id == org.id)).scalar_one()}}


class SubscribeBody(BaseModel):
    plan: str


@api.post("/billing/subscribe")
def subscribe(b: SubscribeBody, org: Organization = Depends(require_role("owner")), db: Session = Depends(get_db)):
    if b.plan not in settings.PLANS:
        raise HTTPException(400, "未知套餐")
    # 生产禁止无支付直接切套餐（否则任意 owner 一条 POST 即可白嫖企业版）
    if settings.IS_PROD:
        raise HTTPException(402, "生产环境须经支付渠道确认后升级（Stripe/微信/支付宝 + 支付回调）")
    # 演示：直接切换；生产此处对接支付（Stripe/微信/支付宝）+ webhooks 确认后再升级
    org.plan = b.plan; org.sub_status = "active"
    org.period_end = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30); db.commit()
    return {"ok": True, "plan": org.plan, "note": "演示环境直接生效；生产需支付确认"}


# ---------------- 仪表盘 ----------------
@api.get("/dashboard")
def dashboard(org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    """仪表盘：计数走 SQL group_by、加权负面只取两列、recent 单独 limit(6)。
    绝不整实体加载全组织 Mention（5 万条时单请求 ~1.1s CPU + 200MB 常驻）。
    JSON 字段与统计口径逐字不变。"""
    scope = (Mention.org_id == org.id, Mention.analyzed == True)  # noqa: E712
    senti = {"positive": 0, "negative": 0, "neutral": 0}     # 预置零值：三/四个键恒在
    risk = {"low": 0, "medium": 0, "high": 0, "critical": 0}
    for s, n in db.execute(select(Mention.sentiment, func.count(Mention.id)).where(*scope).group_by(Mention.sentiment)):
        senti[s] = senti.get(s, 0) + n
    for lv, n in db.execute(select(Mention.risk_level, func.count(Mention.id)).where(*scope).group_by(Mention.risk_level)):
        risk[lv] = risk.get(lv, 0) + n
    total = db.execute(select(func.count(Mention.id)).where(*scope)).scalar_one()
    w_total = w_neg = 0.0
    for s, up in db.execute(select(Mention.sentiment, Mention.upvotes).where(*scope)):   # 只取两列，不载正文
        w = services.influence_weight(up); w_total += w
        if s == "negative":
            w_neg += w
    open_alerts = db.execute(select(func.count(Alert.id)).where(Alert.org_id == org.id, Alert.status == "open")).scalar_one()
    monitors = db.execute(select(func.count(Monitor.id)).where(Monitor.org_id == org.id)).scalar_one()
    # 「最新」按发布时间倒序，不能用 id：智库按原始顺序入库，id 倒序取到的是尾部 27–61 天前的旧文。
    # published_at 为空的历史行回退 created_at（NULL 在 SQLite 里最小，直接排会沉底/错序）。
    latest = func.coalesce(Mention.published_at, Mention.created_at)
    recent = db.execute(select(Mention).where(*scope)
                        .order_by(desc(latest), desc(Mention.id)).limit(6)).scalars().all()
    return {"total_mentions": total, "sentiment": senti, "risk": risk, "open_alerts": open_alerts, "monitors": monitors,
            "negative_ratio": round(senti["negative"] / total, 3) if total else 0,
            "weighted_negative_ratio": round(w_neg / w_total, 3) if w_total else 0,
            "recent": [_mention(m) for m in recent], "mentions_left": services.quota_left(db, org)}


# ---------------- 分析图表 ----------------
@api.get("/analytics")
def analytics(days: int = 14, org: Organization = Depends(current_org), db: Session = Depends(get_db)):
    # days 会直接决定 services.analytics 建多少个日桶（range(days-1,-1,-1)）。
    # 不钳制的话 ?days=700000 一条 GET 就能在 0.25 核小内存容器上建出数百 MB 字典直接 OOM；
    # days<=0 又会让 trend 为空却报 out_of_window=全量。与 _page 同风格收敛到边界，不 500。
    return services.analytics(db, org, max(1, min(90, int(days))))


# ---------------- 管理（超管） ----------------
@api.get("/admin/overview")
def admin_overview(u: User = Depends(current_user), db: Session = Depends(get_db)):
    if not u.is_superuser:
        raise HTTPException(403, "需要管理员")
    return {"users": db.execute(select(func.count(User.id))).scalar_one(),
            "orgs": db.execute(select(func.count(Organization.id))).scalar_one(),
            "mentions": db.execute(select(func.count(Mention.id))).scalar_one(),
            "monitors": db.execute(select(func.count(Monitor.id))).scalar_one()}
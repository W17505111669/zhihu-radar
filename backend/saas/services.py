"""服务层：提及分析 / 计费配额 / 并发监控执行 / 热榜雷达 / 问题深挖 / AI 决策报告。"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import urlparse

from sqlalchemy import select, func, delete
from sqlalchemy.orm import Session

from ..llm import LLMConfig, LLMError, chat_json
from .. import zhihu_api
from . import quality as Q
from . import authenticity as AUTH
from .config import settings
from .database import SessionLocal
from .models import (Organization, Monitor, Mention, Alert, Report, UsageRecord, Membership, User,
                     HotTopic, CrisisEventState, RedTeamRun, LlmBudget)

_log = logging.getLogger(__name__)

# ---------------- 上游大模型错误脱敏（对外统一口径，原文只进 logger） ----------------
# 上游 4xx 响应体可能带密钥掩码片段 / request id / 内部网关信息，绝不回吐给 API 调用方。
_AI_UNAVAILABLE = "AI 服务暂不可用，请稍后重试"
_AI_UNCONFIGURED = "未配置大模型 LLM_API_KEY，请先配置或改用演示数据"


def _ai_fail(where: str, e: Exception, cfg: LLMConfig = None) -> str:
    """LLM 失败：完整原文进 logger，对外只留统一脱敏文案。
    未配 Key 属本地配置问题（非上游错误），保留「配置」字样以便前端诚实降级到演示分支。"""
    _log.warning("[llm] %s 调用失败：%s", where, e)
    if cfg is not None and not cfg.enabled:
        return _AI_UNCONFIGURED
    return _AI_UNAVAILABLE

# ---------------- 单条分析（失败不吞，交由上层标记待重试） ----------------
_ANALYZE_SYS = """你是企业舆情分析引擎。判断一条知乎内容对目标品牌的情感、风险、真实性与主题。
铁律：只依据给定文本，不编造；客观中立。只输出 JSON：
{"sentiment":"positive|negative|neutral","sentiment_score":-1到1,"risk_level":"low|medium|high|critical","risk_reason":"风险点(无则空)","topics":["主题1","2"],"is_competitor":true/false,"matched_brand":"命中的品牌或竞品名","authenticity":"real_user|suspected_ad|suspected_troll|sarcasm",""" + AUTH.EXTRA_FIELDS + """}
风险判据：负面+高传播(赞同高)/质量安全/集体投诉/公关危机 → high/critical；一般吐槽 → medium；中性/正面 → low。

真实性判据见下方完整 rubric。**authenticity 只填你的初判，最终档位由下游代码按 ad_ratio 阈值复核**；
你的首要任务是把 ad_ratio 估准、把 ad_evidence 摘准（必须是正文连续子串）。

""" + AUTH.RUBRIC + """

输出要求（最高优先级，覆盖上面的篇幅倾向）：必须返回 JSON 模板里的**全部字段**，一个都不能少。
sentiment / sentiment_score / risk_level / risk_reason / topics 与真实性判定**同等重要**，
不得因为真实性 rubric 篇幅长就只回答真实性那几项。
目标品牌不是真实品牌时（例如「全网热榜」），情感按**内容自身的情绪倾向**判，
不要因此返回 null、省略字段或只输出 authenticity 相关键。
risk_reason 无风险时给空串（不要省略键），topics 给内容主题（至少 1 个）。
缺任何一个键都会被判为分析失败、该条内容被直接丢弃。
"""


def analyze_mention(text: str, brand: str, competitors: list, upvotes, cfg: LLMConfig) -> dict:
    # 赞同缺失时**不能**把字面「None」喂给模型：它既可能当成 0，也可能当成字符串噪声，
    # 而「高传播」是风险分级判据之一。用项目统一口径「未返回」，并明确告诉模型不得据此推断传播量。
    up = Q.int_or_none(upvotes)
    up_txt = str(up) if up is not None else "未返回（接口未提供，不代表 0，不要据此判断传播量）"
    body = text[:1500]
    user = f"目标品牌：{brand}\n竞品：{competitors}\n赞同数：{up_txt}\n知乎内容：{body}"
    r = chat_json(_ANALYZE_SYS, user, cfg)  # 失败抛 LLMError，不静默伪造
    # 真实性档位由**代码按比例判**，不采纳模型的 authenticity 字段（它只负责估比例 + 摘证据）。
    # 校验不通过（比例非数 / 越界 / ratio>0 却无原文证据）一律抛 LLMError，走上层既有「待重试」，
    # **绝不回落 real_user 冒充已判定** —— 那正是本项目禁止的「填默认值假装分析过」。
    j = AUTH.parse(r, body)
    if not j["ok"]:
        raise LLMError(f"真实性判定无效：{j['error']}")
    # 情感/风险/主题**必须与真实性同等严格**：原来这五项走 r.get(key, 默认值)，
    # 模型少返回一个键就静默变成 neutral / 0.0 / low / "" / []，
    # 上层还把它当「已分析」落库并渲染徽标 —— 正是本项目红线禁止的「填默认值冒充已分析」。
    # 实测踩过：随包热榜 150 条**全部**恰好等于这五个默认值（品牌 2959 条同函数同提示词
    # 却给出 58 种分值、topics 仅 3 条为空），只有走 AUTH.parse 校验的真实性是真实判定。
    # 注意区分「键缺失」与「值为空」：risk_reason 空串、topics 空列表都是**合法**判定结果
    # （品牌语料 52% 的 risk_reason 为空），只有**键不存在或类型/枚举不对**才算没判。
    _need = {
        "sentiment": ("positive", "negative", "neutral"),
        "risk_level": ("low", "medium", "high", "critical"),
    }
    for k, allowed in _need.items():
        if r.get(k) not in allowed:
            raise LLMError(f"情感/风险判定缺失或非法：{k}={r.get(k)!r}")
    if "sentiment_score" not in r:
        raise LLMError("情感判定缺失：sentiment_score 未返回")
    try:
        score = float(r["sentiment_score"])
    except (TypeError, ValueError):
        raise LLMError(f"情感判定非法：sentiment_score={r['sentiment_score']!r}")
    if not -1.0 <= score <= 1.0:
        raise LLMError(f"情感判定越界：sentiment_score={score}")
    if not isinstance(r.get("risk_reason"), str):
        raise LLMError("风险判定缺失：risk_reason 未返回（空串合法，缺键不合法）")
    if not isinstance(r.get("topics"), list):
        raise LLMError("主题判定缺失：topics 未返回（空列表合法，缺键不合法）")
    return {
        "sentiment": r["sentiment"], "sentiment_score": score,
        "risk_level": r["risk_level"], "risk_reason": r["risk_reason"],
        "topics": r["topics"][:5], "is_competitor": bool(r.get("is_competitor", False)),
        "matched_brand": r.get("matched_brand", brand),
        "authenticity": j["final_label"],
        "ad_ratio": j["ad_ratio"], "ad_evidence": j["ad_evidence"],
        "has_ad_component": j["has_ad_component"], "authenticity_reason": j["reason"],
    }


# 「隐性危机」判据：加权负面占比 − 声量负面占比 超过 10 个百分点。
# 全站唯一口径，简报与副驾驶共用。此前简报是 >0pp（任何正差都定性成危机，
# 对进位噪声敏感），副驾驶是 >10pp，同一个量两套说法。
# 收敛方向是把简报**收紧**到副驾驶口径——绝不能反过来把这里放宽成 0 来对齐，
# 那会让危机标签对任何正差恒真，正是本项目一直在治的假闸门。
HIDDEN_CRISIS_GAP = 0.1


def influence_weight(upvotes) -> float:
    """知乎影响力权重：log2(赞同+2)，高赞大 V 远超水贴。

    **口径声明**：赞同缺失（None）时返回下界 1.0，这是排序用的**占位下界，不是测量值** ——
    它与「真实 0 赞」数值相同但语义不同。凡把加权占比当事实呈现的地方（简报/情报），
    必须同时披露 missing_votes() 的缺失条数，不能让用户以为全部条目都有真实赞同。
    """
    import math
    try:
        return math.log2(max(0, int(upvotes or 0)) + 2)
    except (TypeError, ValueError):
        return 1.0


def missing_votes(ms) -> int:
    """统计一批提及里「接口未返回赞同」的条数（None 与真实 0 严格区分）。"""
    return sum(1 for m in ms if getattr(m, "upvotes", None) is None)


# ---------------- Webhook SSRF 防护（仅官方 HTTPS 机器人域名 + 官方机器人路径 + 标准端口） ----------------
WEBHOOK_HOSTS = {"open.feishu.cn", "open.larksuite.com", "qyapi.weixin.qq.com", "oapi.dingtalk.com"}
WEBHOOK_PATHS = {
    "open.feishu.cn": "/open-apis/bot/",
    "open.larksuite.com": "/open-apis/bot/",
    "qyapi.weixin.qq.com": "/cgi-bin/webhook/",
    "oapi.dingtalk.com": "/robot/",
}


def webhook_allowed(url: str) -> bool:
    """空串允许（清除）；非空必须 https + hostname 精确命中官方白名单 + 标准端口 + 官方机器人路径。
    堵 http://、内网 IP、非白名单域名、后缀伪装、userinfo 绕过、非标准端口与任意路径探测。"""
    u = (url or "").strip()
    if not u:
        return True
    try:
        p = urlparse(u)
        port = p.port
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    if p.scheme != "https" or host not in WEBHOOK_HOSTS:
        return False
    if port not in (None, 443) or p.username or p.password:
        return False
    return (p.path or "").startswith(WEBHOOK_PATHS[host])


# ---------------- 反幻觉：逐字原文接地校验（堵幽灵 ID + 空串/短词逃逸 + 词边界绕过） ----------------
_CJK = r"一-鿿"


def _norm(t: str) -> str:
    """折叠空白为单空格；只删除「CJK 与 CJK 之间」的空格（容忍换行拼接）。
    绝不删除拉丁词内空格——否则 the rapist 会被归一化成 therapist 而误判接地。"""
    t = re.sub(r"\s+", " ", t or "").strip()
    return re.sub(rf"(?<=[{_CJK}]) (?=[{_CJK}])", "", t)


def quote_grounded(quote, aid, valid: dict) -> bool:
    """引用须为字符串 + 实义字符 ≥4 + 来源 ID 真实存在（容忍 int/str）+ 逐字原文子串。
    纯拉丁引用额外要求词边界（堵 rapist ⊂ therapist）；中英混排不再丧失词边界保护。"""
    if not isinstance(quote, str):          # 非字符串（LLM 返回 int/list）判为不接地，不崩溃
        return False
    q = quote.strip()
    if not q:
        return False
    if aid not in valid:
        try:
            aid = int(aid)
        except (TypeError, ValueError):
            return False
    if aid not in valid:
        return False
    src = valid[aid]
    if not isinstance(src, str):
        return False
    nq, nsrc = _norm(q), _norm(src)
    if len(re.sub(r"[\W_]+", "", nq)) < 4:   # 拦「的」「，」「官方」等无意义短引用刷接地率
        return False
    if nq not in nsrc:
        return False
    if re.fullmatch(r"[\x00-\x7f]+", nq):    # 纯拉丁：要求词边界
        return re.search(r"(?<![A-Za-z0-9])" + re.escape(nq) + r"(?![A-Za-z0-9])", nsrc) is not None
    return True


def fire_webhook(org, message: str, severity: str = "high") -> bool:
    """真实推送告警到飞书/企微/钉钉（按 URL 适配 JSON 格式）。未配置或非白名单则跳过（防 SSRF 脏数据绕过）。"""
    url = (getattr(org, "webhook_url", None) or "").strip()
    if not url or not webhook_allowed(url):
        return False
    text = f"【舆情雷达 · {severity.upper()} 告警】{org.name}\n{message}"
    payload = {"msg_type": "text", "content": {"text": text}} if ("feishu" in url or "larksuite" in url) else {"msgtype": "text", "text": {"content": text}}
    try:
        import httpx
        with httpx.Client(timeout=5) as c:
            resp = c.post(url, json=payload)
        if resp.status_code >= 300:      # HTTP 层失败不得谎报「已发送」
            return False
        try:
            body = resp.json()
        except Exception:
            return True                  # 2xx 但非 JSON，视为送达
        for k in ("code", "StatusCode", "errcode"):   # 厂商业务码：飞书 code/StatusCode、企微/钉钉 errcode
            if k in body:
                try:
                    return int(body[k]) == 0
                except (TypeError, ValueError):
                    return False
        return True
    except Exception:
        return False


def period() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")


def usage_this_month(db: Session, org_id: int, kind: str) -> int:
    return db.execute(select(func.coalesce(func.sum(UsageRecord.count), 0)).where(
        UsageRecord.org_id == org_id, UsageRecord.kind == kind, UsageRecord.period == period())).scalar_one()


def record_usage(db: Session, org_id: int, kind: str, n: int, *, commit: bool = True):
    """记账的**唯一入口**：组织用量 + 全站预算用量必须同时记。

    2026-12-06 坐实：run_monitor 与 deep_harvest_monitor 从前**直接 db.add(UsageRecord(...))**，
    绕过本函数 —— 于是全站 llm_budget 从来没统计过这两条**花费最大**的批量路径。
    任何新增记账点一律走这里，不许再自己 new UsageRecord（有回归用例扫全文件）。
    commit=False 供调用方在自己的事务里合并提交（批量路径随后还要写 monitor.last_run_at）。
    """
    db.add(UsageRecord(org_id=org_id, kind=kind, count=n, period=period()))
    # 真实大模型调用同时记一笔**全站**用量。record_usage 只在真实 LLM 成功后被调用，
    # 所以这里就是唯一且准确的计费点；演示分支从不进来，不会虚增。
    if kind == "mention_analysis" and n > 0:
        bump_global_llm(db, n, commit=False)
    if commit:
        db.commit()


def global_llm_used(db: Session) -> int:
    row = db.get(LlmBudget, period())
    return int(row.used) if row else 0


def global_llm_left(db: Session) -> int:
    return max(0, settings.LLM_MONTHLY_BUDGET - global_llm_used(db))


def bump_global_llm(db: Session, n: int, *, commit: bool = True):
    """全站月度用量 +n。**不随演示沙盒清理而消失**（llm_budget 无 org_id，prune 碰不到）。

    并发：配额闸门只持**本组织**锁，不同组织可并行分析，所以「读-改-写」会丢计数。
    这里用 SQL 侧 `used = used + n` 原子自增；本月首行用 SAVEPOINT 插入，
    撞主键（别的组织刚建好）就退回自增，**绝不 rollback 外层事务**——
    调用方 record_usage 刚 add 的 UsageRecord 还在同一事务里，回滚会把它一起丢掉。
    """
    from sqlalchemy import update
    from sqlalchemy.exc import IntegrityError
    p = period()
    inc = update(LlmBudget).where(LlmBudget.period == p).values(used=LlmBudget.used + n)
    if db.execute(inc).rowcount == 0:
        try:
            with db.begin_nested():
                db.add(LlmBudget(period=p, used=n))
        except IntegrityError:
            db.execute(inc)
    if commit:
        db.commit()


def quota_left(db: Session, org: Organization) -> int:
    limit = settings.PLANS.get(org.plan, settings.PLANS["free"])["mentions_per_month"]
    return max(0, limit - usage_this_month(db, org.id, "mention_analysis"))


def effective_left(db: Session, org: Organization) -> tuple[int, str]:
    """本次真正可用的分析次数 = min(组织订阅配额, 全站共享预算)，并给出用尽原因。

    【为什么必须在**取数处**取小，而不是只在路由入口挡一下】
    2026-12-06 全路由 ast 扫描坐实的真实绕过口：`/monitors/{id}/run`、`/mentions/{id}/retry`
    从前只查组织配额；`/monitors/{id}/deep-harvest` 虽然入口 `_need_quota(cost=1)`，
    但 max_items 可到 500 —— **按 1 次过闸却可能花掉 500 次**。
    沙盒升 pro(5000) 后，匿名者 demo-login → 循环打 run 就能越过全站预算继续烧主办方的 Key：
    `record_usage` 会把 llm_budget 加上去，可这条路径从来不读它。
    批量循环用本函数返回的数截断，才是真正堵住，而不是入口象征性拦一下。

    原因文案必须区分「本组织配额用尽（该升级套餐）」与「本站共享额度用尽（不是你的错）」，
    否则评委会以为自己该付费。
    """
    o = quota_left(db, org)
    if o <= 0:
        return 0, "本月本组织分析配额已用尽，请升级套餐"
    g = global_llm_left(db)
    if g <= 0:
        return 0, "本站本月共享 AI 体验额度已用尽，请稍后再试；或自行部署并配置自己的 LLM_API_KEY"
    return min(o, g), ""


def _strip(t: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", t or "").strip()


def _edit_time(it: dict):
    """发布时间：优先 CreateTime（创建时间，语义明确），缺失才退 EditTime。

    官方文档把 EditTime 定义为「发布或更新」——二义，用它当发布时间会把老帖顶成新的。
    CreateTime 文档未列但实测存在（105/105 条都有），所以用 .get() 容错、缺失置 None。
    """
    for k in ("CreateTime", "EditTime"):
        v = it.get(k)
        if not v:
            continue
        try:
            return dt.datetime.fromtimestamp(int(v), dt.timezone.utc)
        except (TypeError, ValueError, OSError):
            continue
    return None


# ---------------- 并发监控执行（后台任务 + 进度） ----------------
_runs: dict = {}
_runs_lock = threading.Lock()
_org_locks: dict = {}
_org_guard = threading.Lock()


def _org_lock(org_id: int):
    with _org_guard:
        return _org_locks.setdefault(org_id, threading.Lock())


def run_monitor(db: Session, monitor: Monitor, cfg: LLMConfig, progress: dict = None) -> dict:
    org = db.get(Organization, monitor.org_id)
    if not zhihu_api.configured():
        return {"ok": False, "reason": "需配置 ZHIHU_ACCESS_SECRET 才能取真实知乎数据", "new": 0, "alerts": 0}
    pushes = []
    with _org_lock(org.id):   # 串行化同组织运行，堵配额 TOCTOU
        # 与深采共用实测排序的检索面：竞品组合排最前，cap 再小也不会整侧漏竞品
        all_q = harvest_queries(monitor)
        queries, dropped = Q.take_dims(all_q, 6)
        # 去重只需 external_id：列查询，不把整表正文拉进内存（与深采口径一致）
        seen = set(db.execute(select(Mention.external_id).where(Mention.monitor_id == monitor.id)).scalars())
        left, _why = effective_left(db, org)   # 取小：批量循环天然被全站预算截断
        if left <= 0:
            # 额度为 0 就别再打知乎搜索了 —— 否则白烧搜索额度却一条也分析不了。
            return {"ok": False, "reason": _why, "new": 0, "analyzed": 0, "failed": [],
                    "alerts": 0, "quota_left": 0, "dimensions": len(queries),
                    "dims_dropped": dropped, "filtered_low_quality": 0, "filtered_reasons": {}}
        todo = []
        filtered: dict = {}
        for qy in queries:
            try:
                items = zhihu_api.zhihu_search(qy, 10)
            except zhihu_api.ZhihuError:
                continue
            for it in items:
                eid = str(it.get("ContentID") or it.get("ContentToken") or "")
                text = _strip(Q.body_text(it))
                if not eid or eid in seen or not text:
                    continue
                q = Q.quality(it, text)
                if not q["pass"]:
                    # 不入库但**计数留证**：让用户知道本次砍了多少、为什么砍
                    filtered[q["reason"]] = filtered.get(q["reason"], 0) + 1
                    seen.add(eid)
                    continue
                if len(todo) >= left:      # 先判后收：配额为 0 时一条都不分析，绝不超额
                    break
                seen.add(eid); todo.append((eid, it, text))
            if len(todo) >= left:
                break
        if progress is not None:
            progress["total"] = len(todo)

        def work(t):
            eid, it, text = t
            try:
                return (eid, it, text, analyze_mention(text, monitor.brand, monitor.competitors or [], Q.int_or_none(it.get("VoteUpCount")), cfg), None)
            except LLMError as e:
                return (eid, it, text, None, str(e)[:80])
        results = []
        if todo:
            with ThreadPoolExecutor(max_workers=5) as ex:
                for r in ex.map(work, todo):
                    results.append(r)
                    if progress is not None:
                        progress["done"] = len(results)
        # 单事务批量写盘（避免碎事务 + 锁库）
        new_count = alert_count = failed = analyzed_count = 0
        pending_alerts = []
        for eid, it, text, a, err in results:
            base = dict(org_id=org.id, monitor_id=monitor.id, external_id=eid, title=it.get("Title", "")[:400],
                        content=text, author=it.get("AuthorName"), upvotes=Q.int_or_none(it.get("VoteUpCount")),
                        url=it.get("Url"), published_at=_edit_time(it), **Q.quality_fields(it, text))
            if a is None:
                db.add(Mention(**base, analyzed=False)); failed += 1; new_count += 1; continue
            m = Mention(**base, sentiment=a["sentiment"], sentiment_score=a["sentiment_score"], risk_level=a["risk_level"],
                        risk_reason=a["risk_reason"], topics=a["topics"], is_competitor=a["is_competitor"],
                        matched_brand=a["matched_brand"], authenticity=a["authenticity"], analyzed=True,
                        ad_ratio=a.get("ad_ratio"), ad_evidence=a.get("ad_evidence") or [],
                        has_ad_component=bool(a.get("has_ad_component")),
                        authenticity_reason=a.get("authenticity_reason") or None)
            db.add(m); new_count += 1; analyzed_count += 1
            if a["risk_level"] in ("high", "critical") and not a["is_competitor"]:
                pending_alerts.append((m, a))
        db.flush()
        for m, a in pending_alerts:
            msg = f"[{a['risk_level']}] {monitor.brand}: {a['risk_reason'] or m.title[:60]}"
            db.add(Alert(org_id=org.id, mention_id=m.id, kind="risk", severity=a["risk_level"], message=msg)); alert_count += 1
            pushes.append((msg, a["risk_level"]))
        if analyzed_count:
            # 走唯一记账入口：从前这里直接 new UsageRecord，全站预算根本没统计到这条批量路径。
            record_usage(db, org.id, "mention_analysis", analyzed_count, commit=False)
        monitor.last_run_at = dt.datetime.now(dt.timezone.utc)
        db.commit()
        result = {"ok": True, "new": new_count, "analyzed": analyzed_count, "failed": failed, "alerts": alert_count,
                  "quota_left": left - analyzed_count, "dimensions": len(queries),
                  "dims_dropped": dropped, "filtered_low_quality": sum(filtered.values()),
                  "filtered_reasons": filtered}
    # 锁外 + 事务外推送：webhook 每次 5s 超时，不得阻塞 SQLite 写锁与同组织串行锁
    for msg, sev in pushes:
        fire_webhook(org, msg, sev)
    return result


# ---------------- 工业级全域深采引擎（多维搜索 → 质量门槛 → 并发分析 → 单事务落库） ----------------
# 检索面与质量门槛统一由 quality.py 提供（实测驱动，浅采/深采/同步脚本同一把尺）。
# 旧的通用投诉词表 _PAIN_WORDS 与实测最高产查询面完全错位，已移入 quality.PAIN_WORDS 按品类配置。
_Q_RE = re.compile(r"zhihu\.com/question/(\d+)")


def harvest_queries(monitor: Monitor) -> list[str]:
    """多维检索面（实测产出率排序）：品牌×竞品 → 品牌×属性 → 品牌×型号 → 用户词 → 场景痛点 → 裸品牌。

    竞品组合排最前是**结构性修复**：原顺序把竞品放最后再 [:16]/[:6] 截断，
    8 个预置产业空间全部只监控到第 1 个竞品（浅采深采丢弃集合逐字相同）。
    """
    return Q.build_queries(monitor.brand, monitor.keywords, monitor.competitors)


def deep_harvest_monitor(db: Session, monitor: Monitor, cfg: LLMConfig, max_items: int = 200,
                         progress: dict = None, max_questions: int = 6,
                         probe_questions: bool = False, max_dims: int = 16,
                         queries: Optional[list] = None) -> dict:
    """全域深采：① 实测排序的多维检索面 → ② 质量门槛筛掉噪声（计数留证）→
    ③ 并发分析 → ④ 单事务批量落库（含全部质量信号字段）。
    真实数据一律走 backend/zhihu_api.py 官方开放接口，url 为真实知乎链接。

    【为什么默认不再用 question_answers 补量】2026-12-05 真实实测：
    该接口只返回 ContentToken/ContentType/Summary/Url —— 约 200 字摘要，
    **无赞同、无作者、无评论**，且与 question_recommendations 共用 100 次/天的稀缺
    question_discovery 池。原实现按 `VoteUpCount or 0` 降序取前 cap 条，这些摘要全部按 0 赞
    沉底、在截断处几乎全被扔掉：花最稀缺的额度换几乎不可用的内容。
    同样 3 次调用花在 zhihu_search（5000 次/天）上约得 18 条合格长文（实测 5.88 条/次）。
    所以问题发现额度留给「阵营深挖」这个真正需要它的功能；确需补量时显式传 probe_questions=True。
    """
    org = db.get(Organization, monitor.org_id)
    if not zhihu_api.configured():
        return {"ok": False, "reason": "需配置 ZHIHU_ACCESS_SECRET 才能取真实知乎数据", "new": 0, "alerts": 0}
    pushes = []
    with _org_lock(org.id):
        seen = set(db.execute(select(Mention.external_id).where(Mention.monitor_id == monitor.id)).scalars())
        left, _why = effective_left(db, org)   # 取小：批量循环天然被全站预算截断
        cap = max(0, min(int(max_items), left))
        if cap == 0:
            return {"ok": False, "reason": _why or "本月分析配额已用尽", "new": 0, "alerts": 0, "quota_left": 0}

        pool: dict = {}          # external_id -> (item, text, event_key)
        q_heat: dict = {}        # question_id -> (最高赞同, url)
        errs, dims = [], []
        filtered: dict = {}
        # queries 显式传入时按传入顺序采（语料同步脚本用它跳过近期已采过的查询词，省额度）
        all_q = list(queries) if queries else harvest_queries(monitor)
        queries_used, dropped = Q.take_dims(all_q, max_dims)
        for qy in queries_used:
            try:
                items = zhihu_api.zhihu_search(qy, 10)
            except zhihu_api.ZhihuError as e:
                errs.append(f"{qy}: {str(e)[:60]}"); continue
            dims.append(qy)
            for it in items:
                url = it.get("Url") or ""
                mq = _Q_RE.search(url)
                up = Q.int_or_none(it.get("VoteUpCount"))
                if mq:
                    qid = mq.group(1)
                    if (up or 0) > q_heat.get(qid, (-1, ""))[0]:
                        q_heat[qid] = (up or 0, f"https://www.zhihu.com/question/{qid}")
                eid = str(it.get("ContentToken") or it.get("ContentID") or "")
                text = _strip(Q.body_text(it))
                if not eid or not text or eid in seen or eid in pool:
                    continue
                q = Q.quality(it, text)
                if not q["pass"]:
                    filtered[q["reason"]] = filtered.get(q["reason"], 0) + 1
                    continue
                pool[eid] = (it, text, f"evt_q{mq.group(1)}" if mq else "")

        # 问题深翻默认关闭（见 docstring）；显式开启时仍逐条过质量门槛，摘要不再无门槛入库
        questions = sorted(q_heat.items(), key=lambda kv: -kv[1][0])[:max_questions] if probe_questions else []
        probed, incomplete = [], 0
        for qid, (_up, qurl) in questions:
            try:
                answers, inc = zhihu_api.question_answers_all(qurl, max_pages=2, limit=50)
            except zhihu_api.ZhihuError as e:
                errs.append(f"q{qid}: {str(e)[:60]}"); continue
            incomplete += 1 if inc else 0
            probed.append({"question_id": qid, "url": qurl, "answers": len(answers), "incomplete": inc})
            for it in answers:
                eid = str(it.get("ContentToken") or it.get("ContentID") or "")
                text = _strip(Q.body_text(it))
                if not eid or not text or eid in seen or eid in pool:
                    continue
                q = Q.quality(it, text)
                if not q["pass"]:
                    filtered[q["reason"]] = filtered.get(q["reason"], 0) + 1
                    continue
                pool[eid] = (it, text, f"evt_q{qid}")
            if len(pool) >= cap * 2:      # 候选够采两倍即停翻页，省官方额度
                break

        # 高赞优先入采；赞同缺失（None）排在**已知 0 赞之后**，绝不与真实 0 赞混为一谈
        def _rank(kv):
            it, text, _ek = kv[1]
            up = Q.int_or_none(it.get("VoteUpCount"))
            return (0 if up is not None else 1, -(up or 0), -len(text))

        cand = sorted(pool.items(), key=_rank)[:cap]
        todo = [(eid, it, text, ek) for eid, (it, text, ek) in cand]
        if progress is not None:
            progress["total"] = len(todo)

        def work(t):
            eid, it, text, ek = t
            try:
                return (eid, it, text, ek, analyze_mention(text, monitor.brand, monitor.competitors or [], Q.int_or_none(it.get("VoteUpCount")), cfg), None)
            except LLMError as e:
                return (eid, it, text, ek, None, str(e)[:80])

        results = []
        if todo:
            with ThreadPoolExecutor(max_workers=5) as ex:
                for r in ex.map(work, todo):
                    results.append(r)
                    if progress is not None:
                        progress["done"] = len(results)

        new_count = alert_count = failed = analyzed_count = 0
        pending_alerts = []
        for eid, it, text, ek, a, err in results:
            base = dict(org_id=org.id, monitor_id=monitor.id, external_id=eid,
                        title=(it.get("Title") or text[:40])[:400], content=text,
                        author=it.get("AuthorName"), upvotes=Q.int_or_none(it.get("VoteUpCount")),
                        url=it.get("Url"), published_at=_edit_time(it), event_key=ek,
                        **Q.quality_fields(it, text))
            if a is None:
                db.add(Mention(**base, analyzed=False)); failed += 1; new_count += 1; continue
            m = Mention(**base, sentiment=a["sentiment"], sentiment_score=a["sentiment_score"], risk_level=a["risk_level"],
                        risk_reason=a["risk_reason"], topics=a["topics"], is_competitor=a["is_competitor"],
                        matched_brand=a["matched_brand"], authenticity=a["authenticity"], analyzed=True,
                        ad_ratio=a.get("ad_ratio"), ad_evidence=a.get("ad_evidence") or [],
                        has_ad_component=bool(a.get("has_ad_component")),
                        authenticity_reason=a.get("authenticity_reason") or None)
            db.add(m); new_count += 1; analyzed_count += 1
            if a["risk_level"] in ("high", "critical") and not a["is_competitor"]:
                pending_alerts.append((m, a))
        db.flush()
        for m, a in pending_alerts:
            msg = f"[{a['risk_level']}] {monitor.brand}: {a['risk_reason'] or m.title[:60]}"
            db.add(Alert(org_id=org.id, mention_id=m.id, kind="risk", severity=a["risk_level"], message=msg)); alert_count += 1
            pushes.append((msg, a["risk_level"]))
        if analyzed_count:
            # 走唯一记账入口：从前这里直接 new UsageRecord，全站预算根本没统计到这条批量路径。
            record_usage(db, org.id, "mention_analysis", analyzed_count, commit=False)
        monitor.last_run_at = dt.datetime.now(dt.timezone.utc)
        db.commit()
        result = {"ok": True, "mode": "deep", "new": new_count, "analyzed": analyzed_count, "failed": failed,
                  "alerts": alert_count, "quota_left": left - analyzed_count, "dimensions": len(dims),
                  "questions_probed": probed, "paging_incomplete": incomplete,
                  "candidates": len(pool), "errors": errs[:8],
                  "dims_dropped": dropped, "filtered_low_quality": sum(filtered.values()),
                  "filtered_reasons": filtered, "question_probe": bool(probe_questions),
                  "quality_gate": {"min_chars": Q.MIN_CHARS, "need_interaction": True,
                                   "acute_bypass": True}}
    for msg, sev in pushes:
        fire_webhook(org, msg, sev)
    return result


def start_run(monitor_id: int, cfg: LLMConfig) -> dict:
    with _runs_lock:
        if _runs.get(monitor_id, {}).get("status") == "running":
            return {"ok": False, "reason": "该监控正在运行"}
        _runs[monitor_id] = {"status": "running", "mode": "shallow", "done": 0, "total": 0, "new": 0, "failed": 0, "alerts": 0,
                             "errors": [], "paging_incomplete": 0}
    threading.Thread(target=_run_bg, args=(monitor_id, cfg), daemon=True).start()
    return {"ok": True, "started": True}


def start_deep_harvest(monitor_id: int, cfg: LLMConfig, max_items: int = 200) -> dict:
    """全域深采后台任务：与浅采共用 run-status 轮询通道，前端无需第二套进度条。"""
    with _runs_lock:
        if _runs.get(monitor_id, {}).get("status") == "running":
            return {"ok": False, "reason": "该监控正在运行"}
        _runs[monitor_id] = {"status": "running", "mode": "deep", "done": 0, "total": 0, "new": 0, "failed": 0, "alerts": 0,
                             "errors": [], "paging_incomplete": 0}
    threading.Thread(target=_run_bg, args=(monitor_id, cfg, max_items), daemon=True).start()
    return {"ok": True, "started": True, "mode": "deep"}


def _run_bg(monitor_id: int, cfg: LLMConfig, max_items: int = 0):
    db = SessionLocal()
    try:
        m = db.get(Monitor, monitor_id)
        prog = _runs[monitor_id]
        r = (deep_harvest_monitor(db, m, cfg, max_items=max_items, progress=prog) if max_items
             else run_monitor(db, m, cfg, progress=prog))
        prog.update({k: r.get(k, 0) for k in ("new", "failed", "alerts")})
        prog["status"] = "done" if r.get("ok") else "error"
        # 失败原因必须能被前端看到：errors / 翻页截断不得被丢弃（否则「完成 0 条」无任何解释）
        errs = list(r.get("errors") or [])
        prog["errors"] = errs
        prog["paging_incomplete"] = r.get("paging_incomplete", 0)
        if r.get("mode") == "deep":
            prog["questions_probed"] = len(r.get("questions_probed") or [])
            prog["dimensions"] = r.get("dimensions", 0)
            if r.get("ok") and not r.get("dimensions") and errs:
                # 全部检索维度失败：一条都没采到却报 done 是谎报成功
                prog["status"] = "error"
                prog["error"] = "全域检索全部失败：" + str(errs[0])[:120]
        if not r.get("ok"):
            prog["error"] = r.get("reason", "执行失败")
    except Exception as e:  # noqa: BLE001
        _log.exception("后台采集任务失败 monitor=%s", monitor_id)
        _runs[monitor_id]["status"] = "error"; _runs[monitor_id]["error"] = str(e)[:100]
    finally:
        db.close()


def run_status(monitor_id: int) -> dict:
    return _runs.get(monitor_id, {"status": "idle"})


def retry_mention(db: Session, m: Mention, cfg: LLMConfig) -> dict:
    org = db.get(Organization, m.org_id)
    lock = _org_lock(org.id)     # 与 run_monitor 同一把组织锁，堵配额 TOCTOU 并发超卖
    # 深采可能持锁数分钟：请求线程绝不无限等待（否则连点重试可占满线程池令整站无响应）
    if not lock.acquire(timeout=2):
        return {"ok": False, "reason": "该组织正在采集，请稍后重试"}
    try:
        _left, _why = effective_left(db, org)
        if _left <= 0:
            return {"ok": False, "reason": _why or "本月分析配额已用尽"}
        monitor = db.get(Monitor, m.monitor_id)
        try:
            a = analyze_mention(m.content, monitor.brand if monitor else "", monitor.competitors if monitor else [], m.upvotes, cfg)
        except LLMError as e:
            return {"ok": False, "reason": _ai_fail("retry_mention", e, cfg)}
        m.sentiment = a["sentiment"]; m.sentiment_score = a["sentiment_score"]; m.risk_level = a["risk_level"]
        m.risk_reason = a["risk_reason"]; m.topics = a["topics"]; m.is_competitor = a["is_competitor"]
        m.matched_brand = a["matched_brand"]; m.authenticity = a["authenticity"]; m.analyzed = True
        m.ad_ratio = a.get("ad_ratio"); m.ad_evidence = a.get("ad_evidence") or []
        m.has_ad_component = bool(a.get("has_ad_component"))
        m.authenticity_reason = a.get("authenticity_reason") or None
        db.commit()
        record_usage(db, org.id, "mention_analysis", 1)
    finally:
        lock.release()
    if a["risk_level"] in ("high", "critical") and not a["is_competitor"]:
        db.add(Alert(org_id=org.id, mention_id=m.id, kind="risk", severity=a["risk_level"],
                     message=f"[{a['risk_level']}] {m.matched_brand}: {a['risk_reason'] or m.title[:60]}")); db.commit()
    return {"ok": True}


# ---------------- 热榜预警雷达（hot_list，批量 1 次 LLM + 告警去重） ----------------
_RELEVANCE_SYS = """判断知乎热榜哪些议题与目标品牌/行业相关。只输出 JSON：
{"hits":[{"index":议题序号(从0起),"score":0到1,"reason":"关联点","risk":"low|medium|high|critical"}]}
只返回相关度>=0.5 的议题；无相关则 hits 为空数组。"""


def hot_radar(db: Session, org: Organization, cfg: LLMConfig) -> dict:
    if not zhihu_api.configured():
        return {"ok": False, "reason": "需配置 ZHIHU_ACCESS_SECRET"}
    monitors = db.execute(select(Monitor).where(Monitor.org_id == org.id)).scalars().all()
    brands = list({m.brand for m in monitors if m.brand})
    if not brands:
        return {"ok": False, "reason": "请先创建监控并设置品牌"}
    try:
        items = zhihu_api.hot_list(30)
    except zhihu_api.ZhihuError as e:
        return {"ok": False, "reason": str(e)}
    if not items:
        return {"ok": True, "scanned": 0, "hits": 0}
    listing = json.dumps([{"index": i, "title": it.get("Title", ""), "summary": it.get("Summary", "")[:80]} for i, it in enumerate(items)], ensure_ascii=False)
    try:
        r = chat_json(_RELEVANCE_SYS, f"品牌/行业：{brands}\n热榜议题：\n{listing}", cfg)  # 1 次批量调用
    except LLMError as e:
        return {"ok": False, "reason": _ai_fail("hot_radar", e, cfg)}
    existing_titles = {a.message.split(" — ")[0] for a in db.execute(select(Alert).where(Alert.org_id == org.id, Alert.kind == "spike")).scalars()}
    hits = 0
    for h in r.get("hits", []):
        try:
            idx = int(h.get("index"))
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < len(items)) or float(h.get("score", 0)) < 0.5:
            continue
        it = items[idx]
        title = it.get("Title", "")
        key = f"[热榜破圈] {title}"          # 按标题去重，不受 LLM reason 措辞波动影响
        if key in existing_titles:
            continue
        url = it.get("Url", "")
        msg = f"{key} — {h.get('reason', '')}" + (f" ｜ {url}" if url else "")
        sev = h.get("risk", "medium")
        db.add(Alert(org_id=org.id, mention_id=None, kind="spike", severity=sev if sev in ("low", "medium", "high", "critical") else "medium", message=msg))
        db.commit(); existing_titles.add(key); hits += 1
        fire_webhook(org, msg, sev)
    return {"ok": True, "scanned": len(items), "hits": hits}


# ---------------- 问题深挖（question_answers + AI 阵营/KOL/情绪） ----------------
_DIVE_SYS = """你是知乎深度舆情分析师。给定某问题下的多条真实高赞回答，提炼结构化洞察。
铁律：只依据给定回答，引用必须逐字来自原文；不编造。
接口**不返回作者名与赞同数**，所以 kol 一律填 null——绝不编造用户名，也不要把回答 ID/ContentToken 当作者。
只输出 JSON：
{"camps":[{"stance":"阵营名","summary":"核心主张","answer_ids":["..."],"kol":null}],
 "consensus":["多数共识"],"crux":"分歧症结","sentiment_arc":"情绪/态度演变拐点描述",
 "key_quotes":[{"answer_id":"...","quote":"逐字原文金句(40~100字)"}]}"""


_NEG_WORDS = r"质疑|反对|负面|差|坑|批评|失望|维权"
_POS_WORDS = r"支持|正面|推荐|好|值|认可|好评"
_NEGATION = r"[不没无非别未]"


def _stance_side(stance: str) -> str:
    """否定词感知的立场判定：关键词紧邻否定前缀则极性翻转，正负相抵判中立。
    「不推荐购买」→ negative；「不支持也不反对」→ neutral。"""
    s = stance or ""
    score = 0
    for pat, pol in ((_NEG_WORDS, -1), (_POS_WORDS, 1)):
        for m in re.finditer(pat, s):
            prev = s[max(0, m.start() - 1):m.start()]
            score += pol * (-1 if re.match(_NEGATION, prev) else 1)
    if score > 0:
        return "positive"
    if score < 0:
        return "negative"
    return "neutral"


def _camp_spectrum(camps, answers, quotes):
    """观点影响力气泡光谱：每阵营一个气泡，x 按立场光谱。

    气泡大小的口径必须诚实：赞同是**可选字段**。2026-12-05 真实联调实测，
    question_answers 只返回 ContentToken/ContentType/Summary/Url，**不带任何赞同字段**，
    所以真实模式下按赞同加权会让所有气泡一样大（恒 log2(0+2)），却仍宣称「按真实赞同加权」。
    口径与 backend/graph.py 一致：缺失一律 None，绝不补 0。
      - 有任一回答返回赞同 → basis="upvotes"，权重 = 该阵营**已知**赞同之和（未返回的不按 0 计入）
      - 全部未返回     → basis="answers"，权重 = 该阵营真实回答条数，UI 必须标注「赞同未返回」
    """
    up = {a["id"]: a.get("upvotes") for a in answers}          # None = 接口未返回
    auth = {a["id"]: a.get("author") for a in answers}         # 作者只认接口字段，绝不用模型编的
    basis = "upvotes" if any(v is not None for v in up.values()) else "answers"
    qmap = {}
    for q in quotes:
        qmap.setdefault(q.get("answer_id"), q.get("quote"))
    out = []
    for c in camps:
        ids = c.get("answer_ids", []) or []
        known = [up[i] for i in ids if isinstance(up.get(i), int)]
        camp_up = sum(known) if known else None               # 一条都没返回 → None，不是 0
        quote = next((qmap[i] for i in ids if qmap.get(i)), "") or c.get("summary", "")
        author = next((auth[i] for i in ids if auth.get(i)), "") or "未返回"
        out.append({"author": author, "stance": c.get("stance", ""),
                    "side": _stance_side(c.get("stance", "")), "upvotes": camp_up,
                    "answer_count": len(ids),
                    "weight": camp_up if basis == "upvotes" and camp_up is not None else len(ids),
                    "quote": quote})
    return out, basis


def deep_dive(question_url: str, cfg: LLMConfig) -> dict:
    if not zhihu_api.configured():
        return {"ok": False, "reason": "需配置 ZHIHU_ACCESS_SECRET"}
    try:
        items, incomplete = zhihu_api.question_answers_all(question_url, max_pages=2, limit=50)
    except zhihu_api.ZhihuError as e:
        return {"ok": False, "reason": str(e)}
    # 优先取回答正文 ContentText，接口只给摘要时降级用 Summary 并如实标注（不谎称已读长文）
    answers = [{"id": str(it.get("ContentToken", f"a{i}")),
                "text": _strip(it.get("ContentText") or it.get("Summary", "")),
                "url": it.get("Url"),
                # 作者同样只认接口字段：question_answers 不返回作者，缺失就是 None（绝不让模型编）
                "author": (it.get("AuthorName") or it.get("Author") or it.get("UserName") or None),
                # 赞同缺失保留 None（绝不补 0）：真实 question_answers 不返回该字段
                "upvotes": it.get("VoteUpCount") if isinstance(it.get("VoteUpCount"), int) else None,
                "is_summary": not bool(it.get("ContentText"))}
               for i, it in enumerate(items) if _strip(it.get("ContentText") or it.get("Summary", ""))]
    if not answers:
        return {"ok": False, "reason": "该问题暂无可用回答正文/摘要"}
    aj = json.dumps([{"id": a["id"], "text": a["text"][:600]} for a in answers[:40]], ensure_ascii=False)
    try:
        r = chat_json(_DIVE_SYS, f"问题：{question_url}\n回答：\n{aj}", cfg)
    except LLMError as e:
        return {"ok": False, "reason": _ai_fail("deep_dive", e, cfg)}
    valid = {a["id"]: a["text"] for a in answers}
    urls = {a["id"]: a["url"] for a in answers}
    quotes = r.get("key_quotes", [])
    grounded = 0
    for q in quotes:
        aid = q.get("answer_id")
        if not quote_grounded(q.get("quote"), aid, valid):   # 堵幽灵 ID + 空串逃逸
            q["quote"] = ""
        else:
            q["url"] = urls.get(aid); grounded += 1
    r["key_quotes"] = [q for q in quotes if q.get("quote")]
    r["grounding_rate"] = round(grounded / len(quotes), 3) if quotes else None   # 无引用可验 ≠ 100% 接地
    r["spectrum"], r["spectrum_basis"] = _camp_spectrum(r.get("camps", []), answers, r["key_quotes"])
    # 阵营卡的 KOL 也必须来自接口：模型没有作者信息，它填的 kol 一律作废（真实实测里它填了 ContentToken）
    for c, s in zip(r.get("camps", []), r["spectrum"]):
        c["kol"] = s["author"] if s["author"] != "未返回" else None
    return {"ok": True, "question_url": question_url, "answer_count": len(answers), "incomplete": incomplete,
            "summary_only": all(a["is_summary"] for a in answers),
            "votes_returned": any(a["upvotes"] is not None for a in answers), "insight": r}


# ---------------- 演示兜底（无 Access Secret 时供评估，明确标注） ----------------
def seed_hot_demo(db: Session, org: Organization) -> int:
    demos = [("[热榜破圈·演示] 某品牌新机屏幕问题登知乎热榜 — 质量话题破圈", "high"),
             ("[热榜破圈·演示] 行业价格战引发老用户讨论 — 价格敏感话题", "medium")]
    existing = {a.message for a in db.execute(select(Alert).where(Alert.org_id == org.id, Alert.kind == "spike")).scalars()}
    n = 0
    for msg, sev in demos:
        if msg in existing:
            continue
        db.add(Alert(org_id=org.id, mention_id=None, kind="spike", severity=sev, message=msg)); db.commit(); n += 1
    return n


def deep_dive_demo() -> dict:
    d = {"ok": True, "demo": True, "question_url": "（演示数据）", "answer_count": 8, "votes_returned": True, "insight": {
        "spectrum_basis": "upvotes",
        "camps": [{"stance": "支持派", "summary": "画质与云台稳定性突出，专业出片够用，值得入手", "kol": "示例·影视工作室", "answer_ids": ["d1", "d2"]},
                  {"stance": "质疑派", "summary": "逆光避障失效炸机与售后推诿影响信任", "kol": "示例·维权飞手", "answer_ids": ["d3", "d4"]},
                  {"stance": "中立观望", "summary": "生态配件更全但价格贵一截，按需选择", "kol": "示例·数码对比", "answer_ids": ["d5"]}],
        "consensus": ["画质与云台获普遍认可"], "crux": "宣传承诺与真实体验（避障/续航）的落差",
        "sentiment_arc": "首发好评 → 逆光炸机事件后负面集中爆发（避障/售后）",
        "grounding_rate": 1.0,
        "key_quotes": [{"quote": "避障在逆光下直接失效，炸机了，官方说是操作问题"}, {"quote": "画质和云台稳定性真的强，出片率很高"}],
        "spectrum": [
            {"author": "维权飞手", "stance": "质疑派", "side": "negative", "upvotes": 3400, "quote": "避障在逆光下直接失效，炸机了，官方说是操作问题"},
            {"author": "航拍老手", "stance": "质疑派", "side": "negative", "upvotes": 2600, "quote": "图传在城市里频繁断连，飞丢过一次，太吓人了"},
            {"author": "测评UP", "stance": "质疑派", "side": "negative", "upvotes": 1900, "quote": "续航虚标，标称46分钟实际悬停不到30分钟"},
            {"author": "行业飞手", "stance": "中立观望", "side": "neutral", "upvotes": 1100, "quote": "固件更新后限飞区误判，正常场地也不让起飞"},
            {"author": "数码对比", "stance": "中立观望", "side": "neutral", "upvotes": 800, "quote": "对比影石，大疆生态和配件更全，但价格贵一截"},
            {"author": "影视工作室", "stance": "支持派", "side": "positive", "upvotes": 1500, "quote": "画质和云台稳定性真的强，出片率很高，专业活儿够用"},
            {"author": "种草达人", "stance": "支持派", "side": "positive", "upvotes": 1200, "quote": "新手友好，一键短片很省心，入门很推荐"},
            {"author": "老用户", "stance": "支持派", "side": "positive", "upvotes": 600, "quote": "售后换新很快，炸机保理赔顺畅，加分"}]}}
    # 与真实返回保持同一字段集（weight / answer_count），前端不必为演示分支特判
    for s in d["insight"]["spectrum"]:
        s["weight"] = s["upvotes"]
        s.setdefault("answer_count", 1)
    return d


# ---------------- 机会雷达（question_recommendations，增长另一半） ----------------
_OPP_SYS = """你是品牌知乎增长顾问。从候选问题中挑出适合品牌做专业答疑/种草的高潜问题（购前咨询/科普/对比），为每个生成知乎风格答疑提纲。只输出 JSON：
{"opportunities":[{"index":序号(从0起),"angle":"切入角度","outline":["要点1","要点2","要点3"]}]}"""


def opportunity_radar(db: Session, org: Organization, cfg: LLMConfig) -> dict:
    if not zhihu_api.configured():
        return {"ok": False, "reason": "需配置 ZHIHU_ACCESS_SECRET"}
    monitors = db.execute(select(Monitor).where(Monitor.org_id == org.id)).scalars().all()
    brands = list({m.brand for m in monitors if m.brand})
    if not brands:
        return {"ok": False, "reason": "请先创建监控并设置品牌"}
    recs, seen_k, errs = [], set(), []
    # 【实测边界】官方 question_recommendations 对品牌词的返回**不稳定**：
    # 同一账号同一天内，Query="大疆"/"影石"/"炸机" 多次返回 0 条，
    # 但 2026-12-07 00:2x 部署路径确实返回了 3 条完全对题的真实问题（带真实 Url）。
    # 曾据前一组观测断言「该接口按话题匹配、不是品牌检索」——**那个因果下得过满，已收回**：
    # 直连探针与部署路径在同一时段给出相反结果，说明还有未查清的因素（缓存/额度/池刷新），
    # 不足以支撑一个确定性的语义结论。此处只记观测，不记未坐实的因果。
    # 两种兜底都实测否决过：① 监控关键词（"大疆 炸机"/"Mavic 3 Pro"）同样 0 条；
    # ② 不传 Query 走账号画像推荐虽有 10 条，却是与品牌完全无关的问题（生活/游戏话题），
    # 贴上真实链接比返回空更违反诚实口径。故保持只用品牌词、拿不到就如实返回空，
    # 由前端说明「本轮未返回候选」并引导看演示形态。
    for b in brands[:5]:                      # 覆盖全部监控品牌，而非只取 brands[0] 丢弃其余
        try:
            for it in zhihu_api.question_recommendations(b, 10):
                k = it.get("Url") or it.get("Title")
                if k and k not in seen_k:
                    seen_k.add(k); recs.append(it)
        except zhihu_api.ZhihuError as e:
            errs.append(str(e)); continue
    if not recs:
        if errs:
            return {"ok": False, "reason": errs[0]}
        return {"ok": True, "opportunities": []}
    listing = json.dumps([{"index": i, "title": r.get("Title", "")} for i, r in enumerate(recs)], ensure_ascii=False)
    try:
        r = chat_json(_OPP_SYS, f"品牌：{brands}\n候选问题：\n{listing}", cfg)
    except LLMError as e:
        return {"ok": False, "reason": _ai_fail("opportunity_radar", e, cfg)}
    out = []
    for o in r.get("opportunities", []):
        try:
            idx = int(o.get("index"))
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(recs):
            out.append({"title": recs[idx].get("Title", ""), "url": recs[idx].get("Url", ""), "angle": o.get("angle", ""), "outline": o.get("outline", [])[:4]})
    return {"ok": True, "opportunities": out}


def opportunity_demo() -> dict:
    return {"ok": True, "demo": True, "opportunities": [
        {"title": "（演示）2026 年第一台无人机怎么选？", "url": "", "angle": "购前科普 + 产品力种草", "outline": ["新手避坑：图传/续航/抗风", "真实样片对比", "官方答疑：售后与炸机保"]},
        {"title": "（演示）运动相机拍 vlog 看哪些参数？", "url": "", "angle": "参数科普 + 场景种草", "outline": ["防抖/码率/低光表现", "创作者实测对比", "官方答疑：配件与生态"]}]}


# ---------------- AI 决策报告（真 LLM，非纯计数） ----------------
_BRIEF_SYS = """你是企业公关/产品决策参谋。基于聚合的真实知乎舆情，生成结构化决策简报。
铁律：根因引用必须逐字来自给定提及原文，不编造；建议要具体可执行。只输出 JSON：
{"overview":"核心舆情综述(80~150字)",
 "root_causes":[{"cause":"负面根因","quote":"逐字原文佐证","mention_id":数字}],
 "competitor_matrix":[{"point":"对比维度","us":"我方口碑","them":"竞品口碑"}],
 "pr_actions":[{"scene":"场景","draft":"可直接用的知乎官方回应草稿(60~120字)"}]}"""


def _evidence_text(m) -> str:
    """长文证据防暴力截断：保留前 600 字 + 风险点相关上下文片段，总计 ≤900 字/条，不丢核心论据。"""
    body = (m.content or "").strip()
    if len(body) <= 600:
        return body
    base = body[:600]
    reason = (m.risk_reason or "").strip()
    kws = [w for w in re.split(r"[\s+,，、/。；;]+", reason) if len(w) >= 2]
    tail = body[600:]
    hit = -1
    for kw in kws:
        p = tail.find(kw)
        if p >= 0:
            hit = 600 + p
            break
    if hit >= 0:
        start = max(600, hit - 40)
        base = base + " … " + body[start:start + 260]
    return base[:900]


def generate_report(db: Session, org: Organization, monitor_id: Optional[int] = None, cfg: LLMConfig = None) -> Report:
    q = select(Mention).where(Mention.org_id == org.id, Mention.analyzed == True)  # noqa: E712
    if monitor_id:
        q = q.where(Mention.monitor_id == monitor_id)
    ms = db.execute(q).scalars().all()
    n = len(ms)
    senti = {"positive": 0, "negative": 0, "neutral": 0}
    risk = {"low": 0, "medium": 0, "high": 0, "critical": 0}
    auth = {"real_user": 0, "suspected_ad": 0, "suspected_troll": 0, "sarcasm": 0}
    topics, comp = {}, 0
    w_total = w_neg = 0.0
    for m in ms:
        senti[m.sentiment] = senti.get(m.sentiment, 0) + 1
        risk[m.risk_level] = risk.get(m.risk_level, 0) + 1
        auth[m.authenticity] = auth.get(m.authenticity, 0) + 1
        comp += 1 if m.is_competitor else 0
        w = influence_weight(m.upvotes); w_total += w
        if m.sentiment == "negative":
            w_neg += w
        for t in (m.topics or []):
            topics[t] = topics.get(t, 0) + 1
    top_topics = sorted(topics.items(), key=lambda x: -x[1])[:8]
    summary = {"total": n, "sentiment": senti, "risk": risk, "competitor_mentions": comp, "authenticity": auth,
               "negative_ratio": round(senti["negative"] / n, 3) if n else 0,
               "weighted_negative_ratio": round(w_neg / w_total, 3) if w_total else 0,
               "top_topics": [{"name": t, "count": c} for t, c in top_topics],
               "high_risk": [{"title": m.title, "url": m.url, "reason": m.risk_reason} for m in ms if m.risk_level in ("high", "critical")][:10]}
    brief = None
    if cfg and cfg.enabled and n:
        # 分层优先采样：全部 critical/high 优先 + 高赞降序，Top 20，绝不盲切漏掉刚爆发的危机
        prio = sorted(ms, key=lambda m: (0 if m.risk_level in ("critical", "high") else 1, -(m.upvotes or 0)))
        sample = [{"mention_id": m.id, "sentiment": m.sentiment, "risk": m.risk_level, "upvotes": m.upvotes,
                   "competitor": m.is_competitor, "authenticity": m.authenticity, "text": _evidence_text(m)} for m in prio[:20]]
        db.commit()      # 样本已物化成纯 dict：先结束只读事务归还池连接，再去等 LLM
        try:
            brief = chat_json(_BRIEF_SYS, f"品牌舆情（{n} 条，声量负面 {senti['negative']}，影响力加权负面 {summary['weighted_negative_ratio']}）：\n{json.dumps(sample, ensure_ascii=False)}", cfg)
            valid = {m.id: m.content for m in ms}
            rcs = brief.get("root_causes", []); grounded = 0
            for rc in rcs:
                if not quote_grounded(rc.get("quote"), rc.get("mention_id"), valid):   # 堵幽灵 ID + 空串逃逸
                    rc["quote"] = ""
                else:
                    grounded += 1
            brief["root_causes"] = [rc for rc in rcs if rc.get("quote")]
            brief["grounding_rate"] = round(grounded / len(rcs), 3) if rcs else None   # 无根因引用可验 ≠ 100%
        except LLMError as e:
            _log.warning("[llm] generate_report 简报生成失败：%s", e)
            brief = None
    summary["brief"] = brief
    # V14 溯源：新生成的简报也必须带来源标记。原来只有 seed_corpus 的预置报告写 demo 键，
    # 在演示组织里现场生成的简报 HTML/Markdown 都零标记，等于把虚构根因当真实结论输出。
    from .seed_corpus import DEMO_NOTICE
    _demo_n = sum(1 for m in ms if Q.is_demo_row(m))
    summary["demo_count"] = _demo_n
    summary["real_count"] = len(ms) - _demo_n
    summary["demo"] = bool(_demo_n)
    summary["notice"] = DEMO_NOTICE if _demo_n else ""
    if brief is not None:
        brief["demo"] = bool(_demo_n)
        brief["notice"] = summary["notice"]
    rep = Report(org_id=org.id, monitor_id=monitor_id, title=f"AI 舆情决策简报 · {period()}", period=period(), summary=summary)
    db.add(rep); db.commit()
    return rep


def report_markdown(rep: Report) -> str:
    s = rep.summary
    a = s.get("authenticity", {})
    lines = [f"# {rep.title}", ""]
    # Markdown 导出与 HTML 战报必须同一口径：HTML 有演示标签而 Markdown 没有，
    # 等于同一份报告两套说法。
    if s.get("notice"):
        _dc, _rc = s.get("demo_count") or 0, s.get("real_count") or 0
        lines += ["> ⚠ " + s["notice"] + (f"（本报告 {_dc} 条离线演示 / {_rc} 条真实采集）" if _rc else ""), ""]
    # V25n：比率只在存储层 round(x,3) 进位一次。这里原来又 round(x*100) 进到整数，
    # 11.5% 与 12.1% 双双塌成 12%，导出件里「加权高于声量」的差当场消失。
    # :.1f 对已是 3 位小数的比率是精确移位，不是第二次进位。缺失印「—」，不补 0。
    def _p1(v):
        return "—" if v is None else f"{v * 100:.1f}%"
    lines += [
             f"- 总提及 {s['total']} · 声量负面占比 {_p1(s.get('negative_ratio'))} · **影响力加权负面占比 {_p1(s.get('weighted_negative_ratio'))}** · 竞品提及 {s['competitor_mentions']}",
             f"- 真实性：真实用户 {a.get('real_user',0)} / 疑似软广 {a.get('suspected_ad',0)} / 疑似水军 {a.get('suspected_troll',0)} / 反串 {a.get('sarcasm',0)}", ""]
    b = s.get("brief")
    if b:
        gr = b.get("grounding_rate")
        # 与 HTML 战报同文案：模板草稿必须标明，否则导出后与真大模型简报无法区分。
        tpl = (["> 模板草稿 · 非大模型生成（公关话术为预置模板，需人工改写后再用）"]
               if (b.get("source") == "template" or s.get("brief_source") == "template") else [])
        lines += ([f"> 原文接地率 {round(gr*100)}%"] if gr is not None else []) + tpl + ["", "## 核心舆情综述", b.get("overview", ""), "", "## 负面根因（附原文佐证）"]
        for rc in b.get("root_causes", []):
            lines.append(f"- **{rc.get('cause','')}**" + (f"　原文：「{rc['quote']}」" if rc.get("quote") else ""))
        lines += ["", "## 竞品攻防对比"]
        for c in b.get("competitor_matrix", []):
            lines.append(f"- {c.get('point','')}：我方 {c.get('us','')} / 竞品 {c.get('them','')}")
        lines += ["", "## 公关回应建议（可直接用）"]
        for a in b.get("pr_actions", []):
            lines.append(f"- **{a.get('scene','')}**：{a.get('draft','')}")
    lines += ["", "## 热议主题"] + [f"- {t['name']}（{t['count']}）" for t in s.get("top_topics", [])]
    if s.get("high_risk"):
        lines += ["", "## 高风险条目"] + [f"- {h['title']} — {h.get('reason','')}" for h in s["high_risk"]]
    return "\n".join(lines)


def demo_report_brief(ms) -> dict:
    """评委演示简报兜底（未配置 LLM 时）：负面根因逐字取自演示提及 → 原文接地率 100%，
    含竞品攻防矩阵 + 可直接红蓝压测的大疆炸机公关草稿。字段与真实 brief 一致。"""
    negs = sorted([m for m in ms if m.sentiment == "negative"], key=lambda m: -(m.upvotes or 0))
    cause_map = {"避障": "逆光场景避障失效炸机，售后被判操作问题", "图传": "城市图传频繁断连导致飞丢，安全隐患突出", "续航": "标称续航与实际悬停差距大，被指虚标"}
    root_causes = []
    for m in negs[:3]:
        cause = next((v for k, v in cause_map.items() if k in (m.content or "")), (m.risk_reason or "负面集中"))
        root_causes.append({"cause": cause, "quote": m.content, "mention_id": m.id})   # 逐字原文 → 接地率 100%
    return {
        "demo": True,
        "overview": "近 14 日大疆无人机口碑声量负面占比 30%，但影响力加权负面高达 46%——避障炸机/图传断连/续航虚标三条高赞维权帖（赞同 3800/2900/2100）主导舆论，属典型「声量小、加权高」的隐性危机，须优先公关处置。",
        "root_causes": root_causes,
        "grounding_rate": 1.0,
        "competitor_matrix": [
            {"point": "炸机售后", "us": "被指推诿、要求用户举证", "them": "影石同价位已主动召回换新"},
            {"point": "逆光避障", "us": "v2.3.0 固件帧丢失致避障失效", "them": "竞品宣传全向避障无逆光盲区"},
            {"point": "生态配件", "us": "生态与配件更全但价格偏高", "them": "影石价格更低、配件开放"},
        ],
        "pr_actions": [
            {"scene": "逆光避障炸机集体维权", "draft": "已紧急调取该用户飞行日志与固件版本，确认逆光场景下视觉传感器动态范围不足是主因。本周五将推送 v2.3.1 固件，增强逆光补偿算法；同步上线《逆光飞行安全指南》短视频。所有因该问题炸机的用户，可凭视频证据联系客服享免费云台校准+避障模块检测。技术不甩锅，责任不推诿。"},
        ],
    }


# ---------------- 王炸：公关回应红蓝对抗沙盘（真·多智能体二轮对抗 + 事实核验） ----------------
# Round 1：3 个独立 System Prompt 的红队 Agent 真并行挑刺 → risk_before 由 3 路加权均值真实算出；
# 蓝队事实核验 + 抗喷改写；Round 2：把蓝队终版真实回传 3 个红队 Agent 复测打分 →
# risk_after 由红队 Round 2 真实算出，绝非蓝队自评（彻底消灭「运动员兼裁判」）。

_RED_PERSONAS = [
    ("踩坑硬核维权用户", 1.2,
     "你是知乎「踩坑硬核维权用户」。专盯赔偿/售后推诿/时间表：官方回应是否给准话、是否打太极、是否让用户举证。"
     "只依据给定真实负面弹药与官方事实卡，不编造。模拟一条最易获高赞的维权恶评，并标出草稿中最易被截图挂热榜的翻车雷区原句。"
     '只输出 JSON：{"attack":"高赞恶评(40~100字)","landmine":"草稿中最易翻车的原句(逐字)","risk_score":0到100,"fact_gap":"与事实矛盾或回避的点"}'),
    ("行业理性大 V", 1.3,
     "你是知乎「行业理性大 V」。专盯技术逻辑漏洞/与官方参数矛盾/甩锅话术：回应是否回避核心矛盾、是否把软件缺陷说成硬件边界、是否甩锅用户操作。"
     "只依据给定真实负面弹药与官方事实卡，不编造。模拟一条理性但锋利的高赞质疑，标出最易翻车的雷区原句。"
     '只输出 JSON：{"attack":"高赞质疑(40~100字)","landmine":"草稿中最易翻车的原句(逐字)","risk_score":0到100,"fact_gap":"与事实矛盾或回避的点"}'),
    ("竞品阴阳杠精", 0.9,
     "你是知乎「竞品阴阳杠精」。专盯行业对比/公关套话/最易被截图挂热榜的金句：拿竞品做对比、抓空话套话、阴阳怪气。"
     "只依据给定真实负面弹药与官方事实卡，不编造。模拟一条最易传播的阴阳恶评，标出最易翻车的雷区原句。"
     '只输出 JSON：{"attack":"高赞阴阳恶评(40~100字)","landmine":"草稿中最易翻车的原句(逐字)","risk_score":0到100,"fact_gap":"与事实矛盾或回避的点"}'),
]


# 危机烈度：真实改变红队画像权重 + 攻击指令 + 弹药条数（不是给分数乘系数造假）
_INTENSITY = {
    "normal": {
        "label": "常规吐槽", "ammo_n": 5,
        "weights": {"踩坑硬核维权用户": 1.2, "行业理性大 V": 1.3, "竞品阴阳杠精": 0.9},
        "extra": "当前烈度：常规吐槽。按知乎日常评论区强度挑刺，不夸大事态。",
    },
    "hotlist": {
        "label": "热榜破圈风暴", "ammo_n": 8,
        "weights": {"踩坑硬核维权用户": 1.3, "行业理性大 V": 1.6, "竞品阴阳杠精": 1.4},
        "extra": ("当前烈度：热榜破圈风暴。该回应已被顶上知乎热榜，围观者含大量非用户路人与媒体，"
                  "任何一句套话都会被截图二次传播。请以「这条回应挂热榜第 3 位、评论区 2 万条」的强度挑刺，"
                  "重点抓最易被截图当标题的金句、被断章取义的风险、以及媒体会追问的点。"),
    },
    "crisis315": {
        "label": "315 级集体维权", "ammo_n": 12,
        "weights": {"踩坑硬核维权用户": 1.8, "行业理性大 V": 1.5, "竞品阴阳杠精": 1.0},
        "extra": ("当前烈度：315 级集体维权。已有用户组织集体投诉、律师介入、监管与消协关注，"
                  "任何模糊承诺都会被当成证据。请以「集体诉讼取证 + 315 晚会曝光」的强度挑刺，"
                  "重点抓赔偿口径是否可执行、时间表是否可核查、是否存在格式条款免责、"
                  "以及是否有人身/财产安全责任被回避。"),
    },
}


def intensity_conf(key: str) -> dict:
    return _INTENSITY.get(key or "normal", _INTENSITY["normal"])


def _retest_sys(persona: str, orig_sys: str) -> str:
    focus = orig_sys.split("只输出 JSON")[0].strip()   # 保留 Round 1 完整画像行为描述，复测角色不缩水
    return (focus + " 现在品牌发布了抗喷终版声明，请你以同一画像真实复测："
            "它是否堵住了你上一轮的攻击点？是否还有翻车风险？客观打分，服气就认，没堵住继续喷。不编造。"
            '只输出 JSON：{"retest_comment":"复测短评(30~80字)","risk_score":0到100,"resolved":true/false}')


_BLUE_SYS = """你是品牌公关蓝队 + 事实核验官。根据 3 路红队攻击与官方事实卡，先逐条核验核心争议，再重写一版抗喷终版声明。
铁律：补偿/时间承诺要具体可执行；与事实卡矛盾的表述必须纠正；不留口实。只输出 JSON：
{"fact_check":[{"issue":"核心争议","verdict":"产品缺陷|用户误用|不实传言","action":"补偿/修复|数据辟谣","basis":"依据事实卡的判定理由"}],
 "rewrite":"抗喷终版声明(80~180字)","fixes":["改动1","改动2"],
 "removed_phrases":["从原稿删去的雷区套话(逐字)"],"added_commitments":["新增的硬核承诺(须逐字出现在rewrite中)"]}"""


def _clamp_score(v) -> int:
    try:
        f = float(v)
        if not math.isfinite(f):        # inf/nan 不再抛 OverflowError
            return 50
        return max(0, min(100, int(round(f))))
    except (TypeError, ValueError, OverflowError):
        return 50


def _weighted_risk(scores_weights) -> int:
    """按画像影响力权重加权均值（真实计算，禁止单模型随口编数字）。"""
    sw = [(s, w) for s, w in scores_weights if s is not None]
    if not sw:
        return 0
    tot = sum(w for _, w in sw) or 1
    return _clamp_score(sum(s * w for s, w in sw) / tot)


def _resolve_fact_card(facts: str, draft: str) -> tuple[str, str]:
    """事实卡来源解析 → (事实卡, 口径说明)。

    知识库补充失败仍降级不中断主流程，但**必须如实上报原因**：
    knowledge 额度耗尽原来被 `except Exception: pass` 静默吞掉，用户只看到「未注入事实卡」，
    以为是产品没做，无法判断该去补额度还是自己填事实卡。
    """
    fact_card = (facts or "").strip()
    if fact_card:
        return fact_card, "已使用你填写的官方事实卡"
    if not zhihu_api.configured():
        return "", "未配置 ZHIHU_ACCESS_SECRET 且未填写事实卡，本轮未注入事实卡"
    try:
        ks = zhihu_api.knowledge_search(draft[:60], limit=5)
    except zhihu_api.ZhihuError as e:
        return "", f"知识库补充失败：{e}（本轮未注入事实卡，事实核查置信度下降）"
    except Exception as e:                                   # noqa: BLE001 — 降级不中断，但如实上报
        return "", f"知识库补充失败：{type(e).__name__}（本轮未注入事实卡）"
    if not ks:
        return "", "知识库检索无命中，本轮未注入事实卡（事实核查置信度下降）"
    return "\n".join(str(x) for x in ks)[:1200], "已由知乎知识库检索补充事实卡"


# 事实核验接地闸门：判定理由必须能在事实卡里**逐字**找到连续片段。
# 判据沿用参数徽章那套「必须是原文子串」，不做语义相似度、不猜阈值分数。
# 8 字是「一个可辨认的中文短语」的下限，短于此的命中（「产品」「用户」「事实卡：」）没有判别力。
_GROUND_MIN = 8


def _longest_common_span(a: str, b: str) -> str:
    """a 中最长的、逐字连续出现在 b 里的片段。O(len(a)*len(b)) 时间、O(len(b)) 空间。"""
    if not a or not b:
        return ""
    best = best_end = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best, best_end = cur[j], i
        prev = cur
    return a[best_end - best:best_end]


def _ground_fact_check(items, fact_card: str) -> list[dict]:
    """给蓝队每条事实核验打上「有没有事实卡原文依据」。

    【为什么必须做】_BLUE_SYS 里「依据事实卡的判定理由」只是提示词里的一句话，
    后端原来零校验直接回传。事实卡为空（未配置 / 知识库额度耗尽 / 无命中）时，
    模型照样输出确定语气的 verdict + basis，界面把它渲染成已核验事实——
    这正是本项目铁律「绝不用生成内容冒充真实数据」要禁的事。
    与副驾驶角标强校验同一套路：接不上地的显式降级并标注，不静默丢弃也不照单全收。
    """
    card = (fact_card or "").strip()
    out: list[dict] = []
    for f in items or []:
        if not isinstance(f, dict):
            continue
        g = dict(f)
        basis = str(g.get("basis") or "")
        if not card:
            g["grounded"] = False
            g["ground_note"] = "本轮未注入事实卡，该判定无事实依据，仅为模型推断"
        else:
            span = _longest_common_span(basis, card)
            if len(span) >= _GROUND_MIN:
                g["grounded"] = True
                g["ground_span"] = span
                g["ground_note"] = "事实卡原文命中：" + span
            else:
                g["grounded"] = False
                g["ground_note"] = f"事实卡中未找到该判定的原文依据（最长命中 {len(span)} 字，不足 {_GROUND_MIN} 字）"
        out.append(g)
    return out


def _kept_commitments(blue: dict, rewrite: str) -> tuple[list[str], int]:
    """新增承诺必须逐字出现在终版声明里——提示词这么要求，后端就得这么校验。

    接不上地的直接剔除并计数（与副驾驶剔除无法溯源角标同口径），
    否则前端 markPhrases 高亮不到，用户以为漏渲染，实际是模型编了一条没写进去的承诺。
    """
    raw = [c.strip() for c in (blue.get("added_commitments") or []) if isinstance(c, str) and c.strip()]
    kept = [c for c in raw if c in rewrite]
    return kept, len(raw) - len(kept)


def pr_redteam(db: Session, org: Organization, draft: str, cfg: LLMConfig, facts: str = "", parallel: bool = True,
               intensity: str = "normal") -> dict:
    if not (draft or "").strip():
        return {"ok": False, "reason": "回应草稿为空"}
    t0 = time.perf_counter()
    ikey = intensity if intensity in _INTENSITY else "normal"
    ic = _INTENSITY[ikey]
    ms = db.execute(select(Mention).where(Mention.org_id == org.id, Mention.sentiment == "negative")).scalars().all()
    ammo = [{"text": m.content[:300], "upvotes": m.upvotes} for m in sorted(ms, key=lambda m: -(m.upvotes or 0))[:ic["ammo_n"]]]
    ammo_json = json.dumps(ammo, ensure_ascii=False)
    db.commit()      # 弹药已物化：先归还池连接，后面 7 次 LLM 调用可能耗时数分钟
    # 事实卡：优先用传入；否则尝试知乎知识库补充（失败降级但不静默，原因见 _resolve_fact_card）
    fact_card, fact_note = _resolve_fact_card(facts, draft)

    def _run(fn, items):
        if parallel:
            with ThreadPoolExecutor(max_workers=3) as ex:
                return list(ex.map(fn, items))
        return [fn(x) for x in items]

    # ---- Round 1：3 个独立红队 Agent 真并行 ----
    def red1(p):
        persona, w, sys = p
        w = ic["weights"].get(persona, w)          # 烈度真实改变画像影响力权重
        sys = sys + "\n" + ic["extra"]
        try:
            r = chat_json(sys, f"官方回应草稿：{draft}\n官方事实卡：{fact_card or '（未提供）'}\n真实负面弹药：{ammo_json}", cfg)
            return {"persona": persona, "attack": r.get("attack", ""), "landmine": r.get("landmine", ""),
                    "risk_score": _clamp_score(r.get("risk_score")), "fact_gap": r.get("fact_gap", ""), "_w": w, "_ok": True}
        except LLMError as e:
            return {"persona": persona, "attack": "", "landmine": "", "risk_score": None, "fact_gap": "", "_w": w, "_ok": False, "_err": str(e)[:80]}
    round1 = _run(red1, _RED_PERSONAS)
    if not any(a["_ok"] for a in round1):
        _log.warning("[llm] pr_redteam round1 三路全失败：%s", [a.get("_err") for a in round1])
        return {"ok": False, "reason": _AI_UNCONFIGURED if not cfg.enabled else _AI_UNAVAILABLE}
    risk_before = _weighted_risk([(a["risk_score"], a["_w"]) for a in round1])

    # ---- 蓝队：事实核验 + 抗喷改写 ----
    pub1 = [{k: a[k] for k in ("persona", "attack", "landmine", "risk_score", "fact_gap")} for a in round1]
    try:
        blue = chat_json(_BLUE_SYS, f"原草稿：{draft}\n官方事实卡：{fact_card or '（未提供）'}\n红队三路攻击：{json.dumps(pub1, ensure_ascii=False)}", cfg)
    except LLMError as e:
        return {"ok": False, "reason": _ai_fail("pr_redteam.blue", e, cfg)}
    rewrite = (blue.get("rewrite") or "").strip()
    if not rewrite:
        return {"ok": False, "reason": "蓝队未产出终版声明"}

    # ---- Round 2：终版真实回传 3 个红队 Agent 复测（风险分由红队算，非蓝队自评） ----
    prev = {a["persona"]: a for a in round1}

    def red2(p):
        persona, w, sys = p
        w = ic["weights"].get(persona, w)
        try:
            r = chat_json(_retest_sys(persona, sys) + "\n" + ic["extra"], f"品牌抗喷终版声明：{rewrite}\n官方事实卡：{fact_card or '（未提供）'}\n你上一轮恶评：{prev.get(persona, {}).get('attack', '')}\n请复测该终版。", cfg)
            return {"persona": persona, "retest_comment": r.get("retest_comment", ""), "risk_score": _clamp_score(r.get("risk_score")),
                    "resolved": bool(r.get("resolved")), "_w": w, "_ok": True}
        except LLMError:
            return {"persona": persona, "retest_comment": "", "risk_score": None, "resolved": False, "_w": w, "_ok": False}
    round2 = _run(red2, _RED_PERSONAS)
    ok2 = [a for a in round2 if a["_ok"]]
    risk_after = _weighted_risk([(a["risk_score"], a["_w"]) for a in round2]) if ok2 else risk_before
    pub2 = [{k: a[k] for k in ("persona", "retest_comment", "risk_score", "resolved")} for a in round2]
    commitments, dropped = _kept_commitments(blue, rewrite)
    return {"ok": True, "round1_red": pub1, "red_team": pub1, "round2_retest": pub2,
            "fact_check": _ground_fact_check(blue.get("fact_check", []), fact_card), "rewrite": rewrite,
            "removed_phrases": blue.get("removed_phrases", []), "added_commitments": commitments,
            "commitments_dropped": dropped,
            "risk_before": risk_before, "risk_after": risk_after, "fixes": blue.get("fixes", []),
            "round2_ok": bool(ok2), "facts_used": bool(fact_card), "fact_note": fact_note,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "intensity": ikey, "intensity_label": ic["label"], "ammo_used": len(ammo)}


def pr_redteam_demo(intensity: str = "normal") -> dict:
    """与真实返回 100% 字段一致的演示（大疆逆光避障炸机实战案例）。
    风险分按所选烈度的画像权重计算，保证与 Round 3 同口径可比。
    事实核验走**同一条**接地闸门 _ground_fact_check，演示不豁免。"""
    ic = intensity_conf(intensity)
    round1 = [
        {"persona": "踩坑硬核维权用户", "attack": "「动态范围不足是主因」？我炸机时全程手动悬停，日志显示视觉模块全黑帧——这是硬件选型偷工减料！赔偿到底给不给准话？", "landmine": "确认逆光场景下视觉传感器动态范围不足是主因", "risk_score": 90, "fact_gap": "回避赔偿与时间表，把软件帧丢失甩成硬件边界"},
        {"persona": "行业理性大 V", "attack": "城市图传断连、续航虚标、限飞误判全没提，只认一个逆光场景，却对固件更新引入的新故障只字不提——技术不甩锅就是甩锅。", "landmine": "技术不甩锅，责任不推诿", "risk_score": 85, "fact_gap": "与官方参数矛盾：v2.3.0 帧丢失为固件逻辑缺陷而非硬件动态范围"},
        {"persona": "竞品阴阳杠精", "attack": "「免费云台校准+避障检测」？避障在逆光下根本没启动，校准个寂寞。隔壁同价位早召回了，这边还在发短视频洗地。", "landmine": "同步上线《逆光飞行安全指南》短视频", "risk_score": 86, "fact_gap": "避障逆光未启动，校准无效；用短视频回避实质补偿"},
    ]
    round2 = [
        {"persona": "踩坑硬核维权用户", "retest_comment": "给了明确固件版本+推送日期+全额理赔且无需举证，认账了，没得喷。", "risk_score": 14, "resolved": True},
        {"persona": "行业理性大 V", "retest_comment": "主动认领软件帧丢失缺陷而非甩锅硬件，逻辑自洽，时间表可核查。", "risk_score": 10, "resolved": True},
        {"persona": "竞品阴阳杠精", "retest_comment": "免费换新+全额理赔比隔壁更实在，暂时挑不出硬伤，但会继续盯推送是否跳票。", "risk_score": 12, "resolved": False},
    ]
    weights = {p[0]: ic["weights"].get(p[0], p[1]) for p in _RED_PERSONAS}
    rb = _weighted_risk([(a["risk_score"], weights[a["persona"]]) for a in round1])
    ra = _weighted_risk([(a["risk_score"], weights[a["persona"]]) for a in round2])
    # 演示事实卡：只放案例里**已有的官方事实**。终版声明里的推送日期/批次/理赔是蓝队
    # 新提出的**承诺**（走 added_commitments 单独标注），不是已核验事实，绝不塞进事实卡
    # 来让接地闸门变绿——那正是本项目一直在治的「让量具恒真」。
    demo_card = ("v2.3.0 强逆光+低空悬停场景视觉模块帧丢失为已知固件逻辑缺陷；"
                 "标称 46min 为无风理想悬停值，实际受风速/负载影响。")
    demo_fc = [
        {"issue": "逆光避障失效炸机", "verdict": "产品缺陷", "action": "补偿/修复",
         "basis": "v2.3.0 强逆光+低空悬停场景视觉模块帧丢失为已知固件逻辑缺陷"},
        {"issue": "续航虚标", "verdict": "用户误用", "action": "数据辟谣",
         "basis": "标称 46min 为无风理想悬停值，实际受风速/负载影响"},
    ]
    demo_rewrite = "经全量复盘近 30 日炸机日志，确认 v2.3.0 固件在强逆光+低空悬停场景存在视觉模块帧丢失（固件逻辑缺陷，非硬件动态范围限制），导致避障失效。v2.3.1 固件将于 5 月 31 日 18:00 准时推送修复；6 月 3 日前完成受影响批次免费换新+炸机全额理赔，无需用户举证操作；72 小时内公布序列号自查入口，进度每日更新。"
    demo_commits, demo_dropped = _kept_commitments({"added_commitments": [
        "v2.3.1 固件将于 5 月 31 日 18:00 准时推送修复",
        "受影响批次免费换新+炸机全额理赔，无需用户举证操作",
        "72 小时内公布序列号自查入口，进度每日更新"]}, demo_rewrite)
    return {"ok": True, "demo": True, "round1_red": round1, "red_team": round1, "round2_retest": round2,
            "fact_check": _ground_fact_check(demo_fc, demo_card),
            "rewrite": demo_rewrite,
            "removed_phrases": ["确认逆光场景下视觉传感器动态范围不足是主因", "技术不甩锅，责任不推诿", "同步上线《逆光飞行安全指南》短视频"],
            "added_commitments": demo_commits, "commitments_dropped": demo_dropped,
            "risk_before": rb, "risk_after": ra, "round2_ok": True,
            "intensity": intensity if intensity in _INTENSITY else "normal", "intensity_label": ic["label"],
            "fixes": ["删除「动态范围不足是主因/技术不甩锅」等甩锅与空话口实", "认领固件逻辑缺陷，给出具体版本+推送日期+免费换新+全额理赔+72h时间表", "用可核查承诺堵死竞品对比与维权追问"],
            "facts_used": True, "fact_note": "演示：已注入大疆实战案例官方事实卡", "elapsed_ms": 8200}


# ---------------- 仪表盘图表数据 ----------------
def analytics(db: Session, org: Organization, days: int = 14) -> dict:
    # 域层也钳一次：这是**分配型**入参（逐天建 dict），任何调用方都不该能把容器打爆。
    days = max(1, min(90, int(days)))
    # 只取统计所需列，不把每条提及的正文 content 全量拉进内存
    ms = db.execute(select(Mention.sentiment, Mention.risk_level, Mention.authenticity, Mention.is_competitor,
                           Mention.upvotes, Mention.topics, Mention.published_at, Mention.created_at)
                    .where(Mention.org_id == org.id, Mention.analyzed == True)).all()  # noqa: E712
    now = dt.datetime.now(dt.timezone.utc)
    buckets = {}
    for i in range(days - 1, -1, -1):
        d = now - dt.timedelta(days=i)
        buckets[d.strftime("%Y-%m-%d")] = {"date": d.strftime("%m-%d"), "positive": 0, "negative": 0, "neutral": 0, "total": 0}
    senti = {"positive": 0, "negative": 0, "neutral": 0}
    risk = {"low": 0, "medium": 0, "high": 0, "critical": 0}
    auth = {"real_user": 0, "suspected_ad": 0, "suspected_troll": 0, "sarcasm": 0}
    topics, comp = {}, 0
    w_total = w_neg = 0.0
    in_window = 0
    for m in ms:
        senti[m.sentiment] = senti.get(m.sentiment, 0) + 1
        risk[m.risk_level] = risk.get(m.risk_level, 0) + 1
        auth[m.authenticity] = auth.get(m.authenticity, 0) + 1
        comp += 1 if m.is_competitor else 0
        w = influence_weight(m.upvotes); w_total += w
        if m.sentiment == "negative":
            w_neg += w
        for t in (m.topics or []):
            topics[t] = topics.get(t, 0) + 1
        ts = m.published_at or m.created_at   # 真实数据按发布时间分桶
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.timezone.utc)
        key = ts.strftime("%Y-%m-%d")   # 年-月-日分桶：跨年同月日不再混入当天声量
        if key in buckets:
            in_window += 1
            buckets[key][m.sentiment] = buckets[key].get(m.sentiment, 0) + 1
            buckets[key]["total"] += 1
    top = sorted(topics.items(), key=lambda x: -x[1])[:8]
    n = len(ms)
    # 趋势图只画近 days 天，但 KPI 卡是全量。真实语料是**跨越数年的历史快照**，
    # 窗口内往往只有个位数条 —— 不显式给出窗口内/窗口外条数，评委会把
    # 「趋势线几乎贴地 + 总提及 2679」读成数据自相矛盾。缺失 ≠ 0，窗口外 ≠ 没有。
    return {"trend": list(buckets.values()), "sentiment": senti, "risk": risk, "authenticity": auth,
            "negative_ratio": round(senti["negative"] / n, 3) if n else 0,
            "weighted_negative_ratio": round(w_neg / w_total, 3) if w_total else 0,
            "topics": [{"name": t, "count": c} for t, c in top], "competitor": comp, "total": n,
            "window_days": days, "in_window": in_window, "out_of_window": n - in_window}


# ---------------- 演示数据（无 Access Secret 时供评估，明确标注） ----------------
_DEMO = [
    ("用了三个月，续航虚标严重，客服还踢皮球", "负面用户", 1800, "negative", -0.7, "high", "质量投诉+客服差+高传播", ["续航", "客服"]),
    ("真心推荐，性价比无敌，售后也及时", "数码博主", 920, "positive", 0.8, "low", "", ["性价比", "售后"]),
    ("对比了竞品A，做工差一截，但价格香", "测评号", 640, "neutral", 0.1, "medium", "与竞品对比做工劣势", ["竞品对比", "做工"]),
    ("批次性屏幕漏光，贴吧已经炸了，建议召回", "维权用户", 3200, "negative", -0.9, "critical", "批次质量问题+集体维权+舆情发酵", ["屏幕", "召回", "集体投诉"]),
    ("中规中矩，日常够用，没什么惊喜", "路人", 120, "neutral", 0.0, "low", "", ["日常使用"]),
    ("系统更新后卡顿明显，论坛一堆人反馈", "科技媒体", 1500, "negative", -0.6, "high", "更新后性能问题+多人反馈", ["系统更新", "卡顿"]),
    ("颜值在线，拍照超出预期，朋友都问链接", "种草达人", 2100, "positive", 0.9, "low", "", ["外观", "拍照"]),
    ("竞品B同价位配置更高，这波有点亏", "理性消费者", 760, "neutral", -0.1, "medium", "竞品性价比对比劣势", ["竞品对比", "配置"]),
    ("客服响应快，换货很爽快，加分", "老用户", 540, "positive", 0.7, "low", "", ["客服", "售后"]),
    ("价格涨了一波，老用户感觉被背刺", "价格敏感", 1100, "negative", -0.5, "medium", "涨价引发老用户不满", ["价格", "涨价"]),
]

_DEMO_DRONE = [
    # 3 条高赞负面（维权炸机/图传断连/续航虚标）——声量占比仅 30%，但影响力加权负面 ≈46%（隐性危机）
    ("避障在逆光下直接失效，炸机了，官方说是操作问题", "维权飞手", 3800, "negative", -0.9, "critical", "避障失灵炸机+售后推诿+集体反馈", ["避障", "炸机", "售后"]),
    ("图传在城市里频繁断连，飞丢过一次，太吓人了", "航拍老手", 2900, "negative", -0.8, "high", "图传断连+飞丢安全隐患+高传播", ["图传", "飞丢", "安全"]),
    ("续航虚标，标称46分钟实际悬停不到30分钟", "测评UP", 2100, "negative", -0.6, "high", "续航虚标", ["续航", "虚标"]),
    # 7 条中低赞正面/中立——声量占多数但单条影响力小
    ("画质和云台稳定性真的强，出片率很高，专业活儿够用", "影视工作室", 80, "positive", 0.9, "low", "", ["画质", "云台", "出片"]),
    ("新手友好，一键短片很省心，入门很推荐", "种草达人", 60, "positive", 0.8, "low", "", ["新手", "一键短片"]),
    ("售后换新很快，炸机保理赔顺畅，加分", "老用户", 50, "positive", 0.7, "low", "", ["售后", "炸机保"]),
    ("日常旅拍够用，便携性不错，性价比尚可", "旅行博主", 45, "positive", 0.6, "low", "", ["旅拍", "便携"]),
    ("对比影石，大疆生态和配件更全，但价格贵一截", "数码对比", 40, "neutral", 0.1, "medium", "与竞品对比价格劣势", ["竞品对比", "价格", "生态"]),
    ("抗风性在沿海实测一般，标称和体感有差距", "沿海航拍", 40, "neutral", -0.1, "medium", "抗风标称与体感差距", ["抗风", "实测"]),
    ("涨价后老用户感觉被背刺，配件还单独收费", "价格敏感", 40, "neutral", -0.1, "medium", "涨价+配件收费", ["价格", "配件"]),
]

# 演示提及发布时间偏移（天）——非均匀分布，趋势图呈现声量爆发曲线而非平直线
_DEMO_TS_OFFSETS = [12, 10, 8, 6, 4, 2, 2, 1, 1, 0]


def seed_demo(db: Session, monitor: Monitor) -> int:
    """载入演示提及。演示数据绝不触发真实 webhook（否则会往企业群推送假危机告警）；单事务批量写。
    全程持组织锁：并发双击「载入演示数据」时第二个请求等锁后 seen 已含首请求行，幂等返回 0，
    不再撞 uq_mention_monitor_external 唯一约束 500。
    锁带 2s 超时（与 retry_mention 同口径）：深采持锁数分钟时不得把 HTTP 请求线程挂死。
    返回 -1 表示没抢到锁，由路由层转 400。"""
    org = db.get(Organization, monitor.org_id)
    lock = _org_lock(org.id)
    if not lock.acquire(timeout=2):
        return -1
    try:
        data = _DEMO_DRONE if any(k in (monitor.brand or "") for k in ("大疆", "无人机", "影石", "航拍")) else _DEMO
        # 去重只需 external_id：列查询，不载入整表正文
        seen = set(db.execute(select(Mention.external_id).where(Mention.monitor_id == monitor.id)).scalars())
        pending = []
        for i, (text, author, up, senti, score, risk, reason, topics) in enumerate(data):
            eid = f"demo-{monitor.id}-{i}"
            if eid in seen:
                continue
            off = _DEMO_TS_OFFSETS[i] if i < len(_DEMO_TS_OFFSETS) else (len(data) - i)
            ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=off, hours=i)
            authenticity = "suspected_ad" if ("种草" in author or "性价比无敌" in text) else ("sarcasm" if "背刺" in text else "real_user")
            m = Mention(org_id=org.id, monitor_id=monitor.id, external_id=eid, title=text[:30], content=text,
                        author="示例·" + author, upvotes=up, url=None, sentiment=senti, sentiment_score=score,
                        risk_level=risk, risk_reason=reason, topics=topics, is_competitor=("竞品" in text),
                        matched_brand=monitor.brand, authenticity=authenticity, analyzed=True, published_at=ts, created_at=ts)
            db.add(m); pending.append((m, risk, reason))
        db.flush()                      # 一次取自增 id，避免逐条 commit 的碎事务
        for m, risk, reason in pending:
            if risk in ("high", "critical"):
                db.add(Alert(org_id=org.id, mention_id=m.id, kind="risk", severity=risk,
                             message=f"[{risk}] {monitor.brand}: {reason}"))
        db.commit()                     # 单事务提交；演示数据不外发 webhook
        return len(pending)
    finally:
        lock.release()


def _sandbox_slug_re():
    """沙盒 slug 精确识别：judge-<产业空间 key>-<8~32 位 hex>（demo-login 的唯一生成规则），
    兼容旧单组织沙盒 dji-judge / dji-judge-<8~32 位 hex>，
    以及 real-login 的 realcorpus-<8~32 位 hex>（真实语料沙盒同样是「一次体验一套」的临时组织，
    不纳入清理就会无界增长：真实语料升到主入口后每套约 2679 条）。
    绝不用 LIKE 'judge-%' 认沙盒——真实客户「Judge Capital」的 slug 也是 judge-capital-<hex>。"""
    from .seed_corpus import SPACES
    keys = "|".join(re.escape(s["key"]) for s in SPACES)
    return re.compile(rf"(?:judge-(?:{keys})-[a-f0-9]{{8,32}}|dji-judge(?:-[a-f0-9]{{8,32}})?|realcorpus-[a-f0-9]{{8,32}})")


_SANDBOX_EMAIL_RE = re.compile(r"(?:real)?judge\+[a-f0-9]{8,32}@brandradar\.demo")

# 固定评委测试账号的沙盒 tag（routers.JUDGE_TAG）。官方交付清单要求「有登录功能须给测试账号」，
# 该账号在每次启动时幂等重建，因此它的 org id 永远是最老的一批 ——
# 不豁免的话，第 keep+1 个评委点一键体验就会把它连同数据一起清掉，公布的口令随即失效。
PROTECTED_SANDBOX_TAGS = frozenset({"cafe0001"})


def prune_demo_sandboxes(db: Session, keep: int = 20):
    """评委演示沙盒有界化：按沙盒 tag 分组，只保留最近 keep 套（每套 9 个产业空间组织），
    超出的连同业务数据一并清理，防无界增长。兼容旧 dji-judge* 单组织沙盒。

    安全红线：
    - 只认 demo-login 生成的精确 slug（见 _sandbox_slug_re），真实客户组织一律不动；
    - **绝不物理 delete(User)**：沙盒账号可能仍是其他组织的成员，删行会留悬空外键，
      在 PRAGMA foreign_keys=ON 下直接 IntegrityError 让整个 demo-login 事务 500。
      改为只停用（is_active=False），且仅限演示专用邮箱。"""
    from sqlalchemy import or_
    rx = _sandbox_slug_re()
    orgs = [o for o in db.execute(select(Organization)
                                  .where(or_(Organization.slug.like("judge-%"),
                                             Organization.slug.like("dji-judge%"),
                                             Organization.slug.like("realcorpus-%")))
                                  .order_by(Organization.id.desc())).scalars()
            if rx.fullmatch(o.slug or "")]
    groups: dict = {}
    for o in orgs:
        groups.setdefault(o.slug.rsplit("-", 1)[-1], []).append(o)
    for tag in list(groups)[keep:]:
        if tag in PROTECTED_SANDBOX_TAGS:
            continue        # 固定评委测试账号必须比任何临时沙盒活得久，见常量注释
        for o in groups[tag]:
            uids = [m.user_id for m in db.execute(select(Membership).where(Membership.org_id == o.id)).scalars()]
            for model in (Alert, Report, UsageRecord, HotTopic, CrisisEventState, RedTeamRun, Mention, Monitor):
                db.execute(delete(model).where(model.org_id == o.id))
            db.execute(delete(Membership).where(Membership.org_id == o.id))
            if uids:
                for u in db.execute(select(User).where(User.id.in_(uids))).scalars():
                    if not _SANDBOX_EMAIL_RE.fullmatch(u.email or ""):
                        continue        # 真实客户账号一律不碰
                    still = db.execute(select(Membership.id).where(Membership.user_id == u.id).limit(1)).first()
                    if still is None:
                        u.is_active = False    # 停用而非删除：永不制造悬空外键
            db.delete(o)
    db.commit()
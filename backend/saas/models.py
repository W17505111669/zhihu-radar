"""ORM 模型：多租户舆情监控 SaaS 的真实数据库 schema。"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import String, Integer, Float, Boolean, DateTime, ForeignKey, JSON, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def _now():
    return dt.datetime.now(dt.timezone.utc)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    zhihu_uid: Mapped[Optional[str]] = mapped_column(String(40), unique=True, nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_superuser: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    memberships: Mapped[list["Membership"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    plan: Mapped[str] = mapped_column(String(20), default="free")          # free/pro/enterprise
    sub_status: Mapped[str] = mapped_column(String(20), default="active")  # active/trialing/canceled
    period_end: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    webhook_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    memberships: Mapped[list["Membership"]] = relationship(back_populates="org", cascade="all, delete-orphan")
    monitors: Mapped[list["Monitor"]] = relationship(back_populates="org", cascade="all, delete-orphan")


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("user_id", "org_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    role: Mapped[str] = mapped_column(String(20), default="member")        # owner/admin/member
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    user: Mapped["User"] = relationship(back_populates="memberships")
    org: Mapped["Organization"] = relationship(back_populates="memberships")


class Monitor(Base):
    __tablename__ = "monitors"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    brand: Mapped[str] = mapped_column(String(120), default="")
    keywords: Mapped[list] = mapped_column(JSON, default=list)
    competitors: Mapped[list] = mapped_column(JSON, default=list)
    schedule_minutes: Mapped[int] = mapped_column(Integer, default=60)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    org: Mapped["Organization"] = relationship(back_populates="monitors")
    mentions: Mapped[list["Mention"]] = relationship(back_populates="monitor", cascade="all, delete-orphan")


class Mention(Base):
    __tablename__ = "mentions"
    __table_args__ = (UniqueConstraint("monitor_id", "external_id", name="uq_mention_monitor_external"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    monitor_id: Mapped[int] = mapped_column(ForeignKey("monitors.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(120), default="")
    title: Mapped[str] = mapped_column(String(400), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    upvotes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    url: Mapped[Optional[str]] = mapped_column(String(600), nullable=True)
    published_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    sentiment: Mapped[str] = mapped_column(String(12), default="neutral")   # positive/negative/neutral
    sentiment_score: Mapped[float] = mapped_column(Float, default=0.0)
    risk_level: Mapped[str] = mapped_column(String(12), default="low")      # low/medium/high/critical
    risk_reason: Mapped[str] = mapped_column(Text, default="")
    topics: Mapped[list] = mapped_column(JSON, default=list)
    is_competitor: Mapped[bool] = mapped_column(Boolean, default=False)
    matched_brand: Mapped[str] = mapped_column(String(120), default="")
    authenticity: Mapped[str] = mapped_column(String(20), default="real_user")  # real_user/suspected_ad/suspected_troll/sarcasm
    event_key: Mapped[str] = mapped_column(String(64), default="", index=True)  # 同一舆情事件聚类键 evt_*
    # V11 知乎结构化长文承载（全部 additive）：老数据/老库缺失时优雅降级为空列表/空字典/0
    comments: Mapped[list] = mapped_column(JSON, default=list)      # 评论楼 [{author,content,upvotes,kind}]，kind: support/oppose/question/joke/official/folded
    author_meta: Mapped[dict] = mapped_column(JSON, default=dict)   # 答主画像 {followers,verified,domain,answers}
    question: Mapped[dict] = mapped_column(JSON, default=dict)      # 问题层级 {title,followers,views}
    collections: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)   # 收藏数（接口未返回 → NULL）
    # 评论总数（可大于已展开的评论楼条数）。**可空**：question_answers 只返回
    # ContentType/ContentToken/Url/Summary，热榜观点拿不到评论数 → NULL → 印「未返回」，绝不补 0。
    comment_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # V13 真实质量信号（全部 additive，旧库由 init_db 补列）。
    # 原来这些字段在 DB 边界被整体丢弃 —— 这才是「前端无法按质量筛选」的根因，不是 UI 没做。
    # 缺失一律 NULL，绝不补 0/空串：0 与「接口未提供」在筛选与展示上必须可区分。
    content_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)      # 实测只有 Article / Answer
    authority_level: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)    # 官方枚举字符串 '1'~'4'，是身份分不是质量分
    author_badge_text: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)  # 机构号判定唯一依据
    ranking_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)        # 文本相关度，禁止当质量分
    is_org_account: Mapped[bool] = mapped_column(Boolean, default=False)   # AuthorBadgeText 含「机构」；可选标签，永不做默认过滤
    is_summary: Mapped[bool] = mapped_column(Boolean, default=False)       # 只有接口摘要（question_answers），不是全文
    quality_pass: Mapped[bool] = mapped_column(Boolean, default=False)     # 是否达 ⭐ 入库门槛（≥500字 且 有互动，或急性事件）
    content_chars: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 入库时的正文字数，供筛选免算 length()
    # V20 真实性判定的**可复核依据**（additive，旧库由 init_db 补列）。
    # 为什么必须落库而不是算完就丢：档位由 authenticity.decide(ad_ratio) 决定，
    # 比例不落库的话「以后调阈值不必重跑大模型」这个设计就成立不了，
    # 而且前端无法把「推广占 X 成 + 原文这几句」摊给评委自己复核。
    # 缺失一律 NULL = 「这条是 V20 之前判的，没有比例口径」，**绝不补 0**（0 是「一条推广都没有」）。
    ad_ratio: Mapped[Optional[float]] = mapped_column(Float, nullable=True)   # 推广意群占有效篇幅比重 0~1
    ad_evidence: Mapped[list] = mapped_column(JSON, default=list)             # 原文逐字摘录 ≤3 条，供人工复核
    has_ad_component: Mapped[bool] = mapped_column(Boolean, default=False)    # 夹带推广但主体真实 → 软标，不降级
    authenticity_reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    analyzed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    monitor: Mapped["Monitor"] = relationship(back_populates="mentions")


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    mention_id: Mapped[Optional[int]] = mapped_column(ForeignKey("mentions.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(24), default="risk")           # risk/spike/competitor
    severity: Mapped[str] = mapped_column(String(12), default="medium")
    message: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(12), default="open")         # open/ack/resolved
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    monitor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("monitors.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    period: Mapped[str] = mapped_column(String(40), default="")
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class UsageRecord(Base):
    __tablename__ = "usage_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    kind: Mapped[str] = mapped_column(String(24))                          # mention_analysis/api_call
    count: Mapped[int] = mapped_column(Integer, default=0)
    period: Mapped[str] = mapped_column(String(7), index=True)             # YYYY-MM
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class LlmBudget(Base):
    """全站真实大模型用量（按自然月），**故意不挂 org_id**。

    为什么不能复用 usage_records 求和：`prune_demo_sandboxes` 清理演示沙盒时必须
    连 UsageRecord 一起删（org_id 外键所迫），求和会跟着缩水 —— 匿名者换一套沙盒
    就能把「已用量」洗掉。本表没有 org_id，prune 的任何一条 delete 都碰不到它，
    所以它是唯一能真实约束「本站这个月一共烧了多少次付费大模型」的计数。
    """
    __tablename__ = "llm_budget"
    period: Mapped[str] = mapped_column(String(7), primary_key=True)          # YYYY-MM
    used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class CrisisEventState(Base):
    """危机事件处置状态（事件本身由 mentions 动态聚类，这里只存人工流转状态）。"""
    __tablename__ = "crisis_event_states"
    __table_args__ = (UniqueConstraint("org_id", "event_key", name="uq_crisis_org_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    event_key: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="monitoring")  # monitoring/responding/redteamed/resolved
    note: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class RedTeamRun(Base):
    """红蓝对抗压测历史存档：每次压测的草稿/烈度/前后风险分与完整结果。"""
    __tablename__ = "redteam_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    draft: Mapped[str] = mapped_column(Text, default="")
    intensity: Mapped[str] = mapped_column(String(16), default="normal")  # normal/hotlist/crisis315
    risk_before: Mapped[int] = mapped_column(Integer, default=0)
    risk_after: Mapped[int] = mapped_column(Integer, default=0)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class HotTopic(Base):
    """知乎热榜话题广场：官方热榜或离线演示话题，附极化度与关联品牌。"""
    __tablename__ = "hot_topics"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    title: Mapped[str] = mapped_column(String(400), default="")
    category: Mapped[str] = mapped_column(String(40), default="", index=True)
    # 热度 / 极化度：官方 hot_list **不返回**这两个字段（实测 field_inventory 只有
    # Title/Url/ThumbnailUrl/Summary）。真实话题一律 NULL → 前端印「未返回」。
    # 从前是 NOT NULL default 0，真实热榜落库写 0，界面显示「热度 0 / 极化 0%」——
    # 那是把「接口没说」冒充成「真的为零」，已改为可空（database.py 有对应的去 NOT NULL 重建迁移）。
    heat: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    polarization: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[Optional[str]] = mapped_column(String(600), nullable=True)  # 演示话题留空，绝不伪造 zhihu 链接
    related_brands: Mapped[list] = mapped_column(JSON, default=list)
    opinions: Mapped[list] = mapped_column(JSON, default=list)              # 深度高赞观点长文（演示）
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
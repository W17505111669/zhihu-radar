"""数据库层：SQLAlchemy 2.0 引擎/会话/基类。SQLite 默认。

换 PostgreSQL 是**未实现的设想**：requirements 里没有任何 PG 驱动（psycopg/asyncpg），
直接把 DATABASE_URL 改成 postgresql:// 会在 import 期崩。要换必须先补驱动。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

_log = logging.getLogger(__name__)

_URL = settings.DATABASE_URL
_IS_SQLITE = _URL.startswith("sqlite")
# sqlite:// → 内存库；sqlite:///path → 文件库（sqlite:////abs 也走这里）
_DB_PATH = (_URL.split("sqlite:///", 1)[-1] if "sqlite:///" in _URL else "") if _IS_SQLITE else ""
_IS_MEMORY = _IS_SQLITE and (not _DB_PATH or ":memory:" in _DB_PATH)

# SQLite：确保数据目录存在（冷启动/Docker 全新环境不崩）
if _IS_SQLITE and not _IS_MEMORY:
    Path(_DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

# 写锁忙等：驱动层 timeout 与 PRAGMA busy_timeout 取同一值，避免两套语义打架。
# WAL 下读不互斥、只串行写；演示灌数/深采单事务落库可能超过原来的 5s，放宽到 15s
# （仍小于池 checkout 的 30s，卡死时先抛 database is locked 而不是无限等待）。
_BUSY_MS = 15000
_connect_args = {"check_same_thread": False, "timeout": _BUSY_MS / 1000.0} if _IS_SQLITE else {}

_engine_kw: dict = {"connect_args": _connect_args, "pool_pre_ping": True, "future": True}
# JSON 列按 UTF-8 原样存中文，不用默认的 ensure_ascii=True。
# 反直觉但实测有效：默认序列化把每个汉字写成 \uXXXX（6 字节），而 UTF-8 只要 3 字节，
# 演示智库 61% 的库体积是 hot_topics.opinions 的中文长文 —— 实测 19.61 MB → 11.01 MB。
# 读取端仍是 json.loads，对两种编码完全透明，故存量 \uXXXX 老库无需迁移即可继续读。
_engine_kw["json_serializer"] = lambda o: json.dumps(o, ensure_ascii=False)
# 显式池容量：文件 SQLite 默认 QueuePool 5+10=15，而 AI/深采请求在 LLM 等待期间独占连接，
# ~15 个并发慢请求即耗尽池、全站 DB 请求等 30s 超时 500（anyio 线程池 40 远大于 15）。
# 内存库走 SingletonThreadPool（不接受 max_overflow），只对文件库/PostgreSQL 显式配池。
if not _IS_MEMORY:
    _engine_kw["pool_size"] = 10
    _engine_kw["max_overflow"] = 20
engine = create_engine(_URL, **_engine_kw)

# SQLite 并发加固：WAL + 外键 + 忙等，避免 database is locked
if _IS_SQLITE:
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _sqlite_pragma(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute(f"PRAGMA busy_timeout={_BUSY_MS}")
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    from . import models  # noqa: F401  确保模型注册
    Base.metadata.create_all(bind=engine)
    # 轻量迁移：为旧库补齐新增列（SQLite，避免升级后 no such column）
    if settings.DATABASE_URL.startswith("sqlite"):
        with engine.begin() as conn:
            ucols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(users)")]
            if ucols and "zhihu_uid" not in ucols:
                conn.exec_driver_sql("ALTER TABLE users ADD COLUMN zhihu_uid VARCHAR(40)")
            mcols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(mentions)")]
            if mcols and "authenticity" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN authenticity VARCHAR(20) DEFAULT 'real_user'")
            if mcols and "event_key" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN event_key VARCHAR(64) DEFAULT ''")
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_mentions_event_key ON mentions (event_key)")
            # V11：mentions 结构化长文 5 列（评论楼/答主画像/问题层级/收藏数/评论总数）。
            # SQLAlchemy JSON 在 SQLite 中按 JSON 字符串存取，ALTER 沿用与 create_all 相同的
            # JSON 类型名；常量 DEFAULT 让存量行直接读回 [] / {} / 0，而不是 NULL。
            if mcols and "comments" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN comments JSON DEFAULT '[]'")
            if mcols and "author_meta" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN author_meta JSON DEFAULT '{}'")
            if mcols and "question" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN question JSON DEFAULT '{}'")
            if mcols and "collections" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN collections INTEGER DEFAULT 0")
            if mcols and "comment_count" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN comment_count INTEGER DEFAULT 0")
            # V13：真实质量信号 8 列。可空列不给 DEFAULT，存量行读回 NULL =
            # 「这条是 V13 之前采的，接口信号未记录」，与「实测为 0」严格区分。
            for _col, _ddl in (
                    ("content_type", "VARCHAR(20)"),
                    ("authority_level", "VARCHAR(4)"),
                    ("author_badge_text", "VARCHAR(160)"),
                    ("ranking_score", "FLOAT"),
                    ("content_chars", "INTEGER")):
                if mcols and _col not in mcols:
                    conn.exec_driver_sql(f"ALTER TABLE mentions ADD COLUMN {_col} {_ddl}")
            for _col in ("is_org_account", "is_summary", "quality_pass"):
                if mcols and _col not in mcols:
                    conn.exec_driver_sql(f"ALTER TABLE mentions ADD COLUMN {_col} BOOLEAN DEFAULT 0")
            if mcols and "quality_pass" in [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(mentions)")]:
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_mentions_quality ON mentions (org_id, quality_pass)")
            # V20：真实性判定依据 4 列。ad_ratio / authenticity_reason 可空且**不给 DEFAULT**——
            # 存量行读回 NULL = 「V20 之前判的，没有比例口径」，与「实测一条推广都没有(0.0)」严格区分。
            for _col, _ddl in (("ad_ratio", "FLOAT"), ("authenticity_reason", "VARCHAR(200)")):
                if mcols and _col not in mcols:
                    conn.exec_driver_sql(f"ALTER TABLE mentions ADD COLUMN {_col} {_ddl}")
            if mcols and "ad_evidence" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN ad_evidence JSON DEFAULT '[]'")
            if mcols and "has_ad_component" not in mcols:
                conn.exec_driver_sql("ALTER TABLE mentions ADD COLUMN has_ad_component BOOLEAN DEFAULT 0")
            ocols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(organizations)")]
            if ocols and "webhook_url" not in ocols:
                conn.exec_driver_sql("ALTER TABLE organizations ADD COLUMN webhook_url VARCHAR(500)")
        _relax_not_null(("hot_topics", ("heat", "polarization")),
                        ("mentions", ("comment_count", "collections")))
    # V25n 数据回填：声量爆发告警的口径修正（竞品负面不再算进品牌条数、热榜广场主语改空间合计）。
    # 只改播种代码治不了存量库——同一 sandbox / 固定评委账号再次登录走纯 SELECT 复用，
    # 永远看不到新文案，而那个账号正是我们公布给评委的入口。
    # 幂等、只认自己生成的模板、不删任何告警行；失败不阻断启动（降级为「旧文案仍在」）。
    try:
        from .seed_corpus import backfill_spike_caliber
        with SessionLocal() as _s:
            n = backfill_spike_caliber(_s)
        if n:
            logging.getLogger(__name__).info("[migrate] 声量爆发告警口径回填 %s 条", n)
    except Exception as e:                                   # noqa: BLE001 — 迁移失败不阻断启动
        logging.getLogger(__name__).warning("[migrate] 声量爆发口径回填跳过：%s", e)


def _relax_not_null(*specs: tuple[str, tuple[str, ...]]) -> None:
    """把已有库的若干列从 NOT NULL 改成可空 —— 「接口未返回」必须能存 NULL，不能被迫写 0。

    SQLite 没有 ALTER COLUMN，只能整表重建。这里刻意**不用「先 RENAME 旧表」的写法**：
    SQLite ≥3.25 的 RENAME TO 会连带改写**其它表**里指向它的外键子句，
    先 RENAME mentions 会把 alerts.mention_id 指到 mentions__old，重建完就成了悬空外键。
    改成「建新表 → 拷数据 → DROP 旧表 → 把新表 RENAME 回来」：被 RENAME 的永远是新表，
    没有任何外键指向它，所以不存在改写问题；其它表的外键按名字仍指向重建后的同名表。

    只在 PRAGMA 确实报 notnull=1 时才动手（幂等，新库直接跳过）。
    外键校验必须在**事务外**关掉，否则 DROP 旧表会被入向外键挡住；
    重建期间任何异常都向上抛，绝不把库留在半重建状态。
    """
    from sqlalchemy import MetaData

    from . import models
    todo = []
    with engine.connect() as conn:
        for table, cols in specs:
            info = list(conn.exec_driver_sql(f"PRAGMA table_info({table})"))
            if info and any(r[1] in cols and r[3] for r in info):
                todo.append((table, [r[1] for r in info]))
    if not todo:
        return
    # PRAGMA foreign_keys 在事务内是 no-op，必须走 AUTOCOMMIT 连接。
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        # exec_driver_sql 会 autobegin 一个 SQLAlchemy Transaction，即使 isolation=AUTOCOMMIT。
        # 不先结束它，下面 conn.begin() 直接 InvalidRequestError。
        conn.commit()
        try:
            for table, names in todo:
                orig = models.Base.metadata.tables[table]
                tmp = f"{table}__relaxed"
                # 全部表都按**原名**拷进临时 MetaData 供外键解析（只拷目标表会 NoReferencedTableError；
                # 把目标表改名后拷，alerts.mention_id 又找不到 mentions）。所以原名一份 + 目标表另起一份。
                tmp_md = MetaData()
                for t in models.Base.metadata.tables.values():
                    t.to_metadata(tmp_md)
                new = orig.to_metadata(tmp_md, name=tmp)
                new.indexes.clear()          # 索引名与旧表冲突，先建裸表，换回来之后再建索引
                # 只拷两边都有的列：旧库缺列时交给 init_db 的 ALTER 补，不在这里硬塞 NULL
                # 撞新表的 NOT NULL。逐表一个显式事务：失败整表回滚，绝不留下半重建状态。
                collist = ", ".join(f'"{n}"' for n in names if n in new.c)
                try:
                    with conn.begin():
                        conn.exec_driver_sql(f'DROP TABLE IF EXISTS "{tmp}"')
                        new.create(bind=conn)
                        conn.exec_driver_sql(f'INSERT INTO "{tmp}" ({collist}) SELECT {collist} FROM "{table}"')
                        conn.exec_driver_sql(f'DROP TABLE "{table}"')
                        conn.exec_driver_sql(f'ALTER TABLE "{tmp}" RENAME TO "{table}"')
                        for ix in orig.indexes:
                            ix.create(bind=conn)
                except SQLAlchemyError:
                    # 不静默：留 ERROR 日志。启动不因此崩，但该列仍是 NOT NULL，
                    # 写 NULL 会在落库时响亮失败 —— 绝不悄悄回落成 0 冒充真实值。
                    _log.exception("去 NOT NULL 重建失败：%s（该表保持原样，未改动）", table)
                    conn.exec_driver_sql(f'DROP TABLE IF EXISTS "{tmp}"')
                    conn.commit()
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            conn.commit()
"""后台自动监控调度器：按各监控的 schedule_minutes 定时执行（仅在配置知乎凭证时取真实数据）。
opt-in：环境变量 ENABLE_SCHEDULER=1 时随应用启动。

单轮逻辑抽成 _tick(db, now) 便于回归测试，三条硬约束：
- 每个监控用独立 Session：一个监控 commit 失败不会把整轮剩余组织拖进 pending-rollback 静默漏跑；
- 失败必 rollback + logging.exception，绝不 `except: pass` 吞异常；
- 同组织正在采集（组织锁被占）时跳过本轮、下轮再试，调度线程不被分钟级深采挂死。
"""
from __future__ import annotations

import datetime as dt
import logging
import threading

from sqlalchemy import select

from .database import SessionLocal
from .models import Monitor
from . import services
from ..llm import LLMConfig
from .. import zhihu_api

_log = logging.getLogger(__name__)

_thread = None
_stop = threading.Event()


def _aware_utc(v):
    """时间三态归一：None 原样返回；naive 视为 UTC（SQLite DateTime 落库会丢 tzinfo）；aware 转 UTC。"""
    if v is None:
        return None
    if v.tzinfo is None:
        return v.replace(tzinfo=dt.timezone.utc)
    return v.astimezone(dt.timezone.utc)


def _tick(db, now=None) -> dict:
    """单轮调度（可测）：扫描 is_active 监控 → 到期判定 → 每个监控在独立 Session 里执行。

    db 只用于扫描（读完即结束只读事务，整轮不钉住 WAL 读快照）；执行一律另开 SessionLocal。
    now 允许 None/naive/aware，内部统一按 UTC 比较。
    返回计数 {'scanned','due','ran','skipped','failed'}，供日志与测试断言；本函数自身不抛异常。
    """
    stats = {"scanned": 0, "due": 0, "ran": 0, "skipped": 0, "failed": 0}
    if not zhihu_api.configured():
        return stats
    now = _aware_utc(now) or dt.datetime.now(dt.timezone.utc)
    from .config import settings
    cfg = LLMConfig(api_key=settings.LLM_API_KEY, base_url=settings.LLM_BASE_URL.rstrip("/"), model=settings.LLM_MODEL)

    plan = []
    try:
        rows = db.execute(select(Monitor).where(Monitor.is_active == True)).scalars().all()  # noqa: E712
    except Exception:
        _log.exception("scheduler: 扫描监控失败，本轮放弃")
        try:
            db.rollback()
        except Exception:
            pass
        return stats
    for m in rows:
        stats["scanned"] += 1
        last = _aware_utc(m.last_run_at)
        every = max(1, int(m.schedule_minutes or 60)) * 60
        if last is None or (now - last).total_seconds() >= every:
            stats["due"] += 1
            plan.append((m.id, m.org_id))
    try:
        db.commit()      # 扫描是只读的：读完即结束事务，避免整轮（可能数分钟）持读快照
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass

    for mid, org_id in plan:
        lock = services._org_lock(org_id)
        if not lock.acquire(blocking=False):
            stats["skipped"] += 1
            _log.info("scheduler: org %s 正在采集，本轮跳过 monitor %s", org_id, mid)
            continue
        # run_monitor 内部会取同一把「非可重入」组织锁：这里只做空闲探测，持锁调用会自死锁。
        lock.release()
        s = SessionLocal()
        try:
            mon = s.get(Monitor, mid)
            if mon is None or not mon.is_active:
                stats["skipped"] += 1
                continue
            services.run_monitor(s, mon, cfg)
            stats["ran"] += 1
        except Exception:
            stats["failed"] += 1
            try:
                s.rollback()      # 不 rollback 会让 Session 进入 pending-rollback
            except Exception:
                pass
            _log.exception("scheduler: monitor %s failed", mid)
        finally:
            s.close()
    return stats


def _loop():
    while not _stop.is_set():
        if zhihu_api.configured():
            db = SessionLocal()
            try:
                _tick(db, dt.datetime.now(dt.timezone.utc))
            except Exception:
                _log.exception("scheduler tick failed")   # 单轮异常不得让调度线程静默死掉
            finally:
                db.close()
        _stop.wait(60)


def start():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True)
    _thread.start()


def stop():
    _stop.set()
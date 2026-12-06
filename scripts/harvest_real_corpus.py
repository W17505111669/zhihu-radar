"""真实知乎语料采集器 · 按实测最优查询面 + 质量分层 + 全信号保留。

设计依据（docs/真实数据质量策略.md 实测）：
  - 计费按请求 → Count 一律拉满 10
  - 查询面合格率：品牌×竞品 90% > 品牌×产品属性 66~80% > 品牌×型号 66.7% > 裸品牌 60% > 抽象痛点 20~44%
  - 查询词硬限 ≤3 词（5 词查询最大赞只有 1）
  - RankingScore / AuthorityLevel 不是质量分，只存不筛
  - 机构号不硬删（官方回应是高价值信号），只打标

只读 backend/.env 取凭证到内存，绝不打印。
产出 JSONL 增量落盘、可断点续跑；不写项目数据库（避免与并行会话冲突）。
"""
from __future__ import annotations

import json
import os
import pathlib
import random
import re
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")
ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "real_harvest_20261205.jsonl"
STATE = ROOT / "data" / "real_harvest_state.json"
OUT.parent.mkdir(parents=True, exist_ok=True)

os.environ["ZHIHU_ACCESS_SECRET"] = re.search(
    r"(?m)^ZHIHU_ACCESS_SECRET=(.+)$", (ROOT / "backend" / ".env").read_text(encoding="utf-8")
).group(1).strip()
sys.path.insert(0, str(ROOT))
from backend import zhihu_api  # noqa: E402
from backend.saas.seed_corpus import SPACES  # noqa: E402

# ---------------- 按产业配置的产品属性词（实测最高产的查询面）----------------
ATTRS = {
    "dji": ["避障", "续航", "图传", "炸机", "画质", "云台", "抗风", "夜景", "电池", "售后",
            "固件", "返修", "防水", "噪点", "稳定性", "夜拍", "跟拍", "便携"],
    "xpeng": ["智驾", "续航", "交付", "充电", "车机", "异响", "做工", "售后", "保值", "泊车",
              "座椅", "底盘", "隔音", "高速领航", "冬季续航", "ota", "刹车", "空间"],
    "huawei": ["续航", "发热", "信号", "影像", "系统", "卡顿", "适配", "屏幕", "售后", "折叠",
               "铰链", "充电", "隐私", "生态", "拍照", "手感", "扬声器", "耐用"],
    "insta360": ["防抖", "画质", "续航", "剪辑", "防水", "夜景", "发热", "售后", "全景", "拼接",
                 "收音", "便携", "夜拍", "潜水", "滑雪", "骑行", "app", "稳定性"],
    "xiaomi": ["交付", "续航", "智驾", "做工", "异响", "车机", "充电", "售后", "保值", "底盘",
               "隔音", "座椅", "泊车", "刹车", "空间", "冬季续航", "ota", "驾驶感受"],
    "mihoyo": ["抽卡", "版本", "剧情", "优化", "氪金", "平衡", "活动", "运营", "卡顿", "建模",
               "音乐", "复刻", "福利", "联机", "手感", "肝度", "美术", "角色"],
    "chagee": ["加盟", "口味", "价格", "出杯", "卫生", "门店", "出海", "热量", "咖啡因", "新品",
               "供应链", "服务", "甜度", "奶基底", "包装", "外卖", "排队", "闭店"],
    "feishu": ["价格", "迁移", "权限", "卡顿", "集成", "会议", "文档", "审批", "安全", "私有化",
               "客服", "替代", "多维表格", "机器人", "打卡", "外部协作", "移动端", "搜索"],
}
PAINS = ["翻车", "投诉", "售后", "质量问题", "虚标", "故障", "维权", "降价", "缺陷", "实测",
         "踩坑", "退货", "翻新", "缩水", "跳票"]
MODELS = {
    "dji": ["Mini 4 Pro", "Air 3", "Mavic 3 Pro", "Neo", "Osmo Pocket 3", "Action 5", "Avata 2", "Osmo 360"],
    "xpeng": ["MONA M03", "P7+", "G6", "G9", "X9", "XNGP"],
    "huawei": ["Mate 70", "Mate X6", "Pura 70", "HarmonyOS NEXT", "nova 13", "乾崑智驾"],
    "insta360": ["X4", "Ace Pro 2", "GO 3S", "X5", "Flow 2 Pro"],
    "xiaomi": ["SU7", "SU7 Ultra", "YU7"],
    "mihoyo": ["原神", "崩坏星穹铁道", "绝区零"],
    "chagee": ["伯牙绝弦", "万里木兰", "花田乌龙"],
    "feishu": ["多维表格", "妙记", "飞书项目"],
}


def _words(q: str) -> int:
    return len([w for w in q.split() if w])


def build_queries(sp: dict) -> list[str]:
    """按实测合格率排序生成查询面，全部 ≤3 词，去重保序。"""
    key, brand = sp["key"], sp["brand"]
    comps = sp.get("competitors") or []
    attrs = ATTRS.get(key, [])
    models = MODELS.get(key, [])
    tiers: list[list[str]] = [[], [], [], [], [], []]
    # T0 品牌×竞品（实测 90%）
    tiers[0] += [f"{brand} {c}" for c in comps]
    # T1 品牌×产品属性（66~80%）
    tiers[1] += [f"{brand} {a}" for a in attrs]
    # T2 品牌×型号 / 型号裸词 / 型号×属性（66.7%，高赞）
    tiers[2] += [f"{brand} {m}" for m in models] + list(models)
    tiers[2] += [f"{m} {a}" for m in models[:4] for a in attrs[:8]]
    # T3 竞品×属性 / 竞品×型号 / 竞品裸词
    tiers[3] += [f"{c} {a}" for c in comps for a in attrs[:10]]
    tiers[3] += [f"{c} {m}" for c in comps for m in models[:3]] + list(comps)
    # T4 品牌×场景痛点（50%）+ 属性×痛点
    tiers[4] += [f"{brand} {p}" for p in PAINS]
    tiers[4] += [f"{a} {p}" for a in attrs[:6] for p in PAINS[:5]]
    # T5 裸品牌兜底（60% 但多机构号）+ 自定义关键词
    tiers[5] += [brand] + [k for k in (sp.get("keywords") or [])]
    out: list[str] = []
    for t in tiers:
        out += [q for q in t if q and _words(q) <= 3]
    return list(dict.fromkeys(out))


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"done_queries": [], "seen_ids": [], "calls": 0, "kept": 0}


def save_state(st):
    STATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def tier_of(n: int, votes: int, comments: int) -> str:
    if n >= 1000 and (votes >= 1 or comments >= 1):
        return "deep"      # 深度长测（对外口径 ≥1000 字）
    if n >= 500 and (votes >= 1 or comments >= 1):
        return "good"      # 推荐入库门槛
    if n >= 500:
        return "long"      # 长但无互动
    if n >= 300:
        return "short"
    return "fragment"


KEEP_FIELDS = ("ContentID", "ContentType", "Title", "ContentText", "Url", "VoteUpCount",
               "CommentCount", "AuthorName", "AuthorAvatar", "AuthorBadge", "AuthorBadgeText",
               "AuthorSignature", "AuthorityLevel", "RankingScore", "CreateTime", "EditTime",
               "Headline", "CommentInfoList")


def main():
    budget = int(sys.argv[1]) if len(sys.argv) > 1 else 4800
    st = load_state()
    seen = set(st["seen_ids"])
    done = set(st["done_queries"])
    calls = st["calls"]
    fh = OUT.open("a", encoding="utf-8")
    rng = random.Random(20261205)
    plans = []
    for sp in SPACES:
        if sp["key"] not in ATTRS:
            continue
        qs = [q for q in build_queries(sp) if q not in done]
        plans.append((sp, qs))
    total_q = sum(len(qs) for _, qs in plans)
    print(f"查询面共 {total_q} 条待跑 · 预算 {budget} 次调用 · 已见 {len(seen)} 条唯一内容", flush=True)

    stop = False
    limits = 0
    retry_qs: list[tuple[str, str]] = []
    for sp, qs in plans:
        if stop:
            break
        key = sp["key"]
        recent_new: list[int] = []
        got = 0
        for qi, q in enumerate(qs, 1):
            limited = False
            if calls >= budget:
                print("预算用尽，停止", flush=True); stop = True; break
            try:
                items = zhihu_api.zhihu_search(q, 10)
            except Exception as e:
                msg = str(e)[:120]
                # 限流 ≠ 额度耗尽：退避后重试，且**不把该查询标记完成**，否则会永久丢掉这条查询面
                if "频率" in msg or "429" in msg or "限流" in msg:
                    limited = True
                    back = min(60, 5 * (2 ** min(limits, 3)))
                    limits += 1
                    print(f"  [{key}] {q} 限流，退避 {back}s（第{limits}次），稍后补跑", flush=True)
                    time.sleep(back)
                    if limits <= 6:
                        retry_qs.append((key, q))
                    continue
                print(f"  [{key}] {q} 失败: {msg}", flush=True)
                if any(k in msg for k in ("30002", "30001", "额度", "quota")):
                    time.sleep(5)
                else:
                    time.sleep(1)
                done.add(q); st["done_queries"] = list(done)
                continue
            calls += 1
            new = 0
            for it in items:
                cid = str(it.get("ContentID") or "")
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                text = it.get("ContentText") or ""
                v = int(it.get("VoteUpCount") or 0)
                cm = int(it.get("CommentCount") or 0)
                t = tier_of(len(text), v, cm)
                rec = {k: it.get(k) for k in KEEP_FIELDS}
                rec.update(_space=key, _query=q, _tier=t, _chars=len(text),
                           _org_inst="机构" in (it.get("AuthorBadgeText") or ""),
                           _has_comments=bool(it.get("CommentInfoList")))
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                new += 1
                if t in ("deep", "good"):
                    got += 1
            fh.flush()
            if not limited:
                done.add(q)
            st["done_queries"] = list(done); st["seen_ids"] = list(seen); st["calls"] = calls
            recent_new.append(new)
            if qi % 20 == 0:
                save_state(st)
                print(f"  [{key}] {qi}/{len(qs)} 调用累计{calls} 唯一{len(seen)} 合格{got}", flush=True)
            # 饱和自适应：连续 12 个查询平均新增 <1.5 条 → 该品牌换下一个
            if len(recent_new) >= 12:
                avg = sum(recent_new[-12:]) / 12
                recent_new = recent_new[-12:]
                if avg < 1.5:
                    print(f"  [{key}] 饱和（近12查询均新增 {avg:.1f}），换下一个品牌", flush=True)
                    break
            time.sleep(0.2 + rng.random() * 0.15)
        save_state(st)
        print(f"[{key}] 完成：合格 {got} 条 · 累计调用 {calls} · 累计唯一 {len(seen)}", flush=True)

    # ---- 限流补跑轮：被限流的查询未标记完成，这里逐条补回 ----
    if retry_qs:
        uniq = list(dict.fromkeys(retry_qs))
        print(f"\n限流补跑轮：{len(uniq)} 条查询待补", flush=True)
        for key, q in uniq:
            if calls >= budget:
                break
            time.sleep(1.0 + rng.random())
            try:
                items = zhihu_api.zhihu_search(q, 10)
            except Exception as e:
                print(f"  补跑仍失败 {q}: {str(e)[:80]}", flush=True)
                continue
            calls += 1
            add = 0
            for it in items:
                cid = str(it.get("ContentID") or "")
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                text = it.get("ContentText") or ""
                v, cm = int(it.get("VoteUpCount") or 0), int(it.get("CommentCount") or 0)
                t = tier_of(len(text), v, cm)
                rec = {k: it.get(k) for k in KEEP_FIELDS}
                rec.update(_space=key, _query=q, _tier=t, _chars=len(text),
                           _org_inst="机构" in (it.get("AuthorBadgeText") or ""),
                           _has_comments=bool(it.get("CommentInfoList")))
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                add += 1
            fh.flush()
            done.add(q)
            print(f"  补跑成功 {q} → 新增 {add}", flush=True)
        st["done_queries"] = list(done); st["seen_ids"] = list(seen); st["calls"] = calls

    fh.close()
    save_state(st)
    print(f"\n总计：调用 {calls} 次 · 唯一内容 {len(seen)} 条 · 落盘 {OUT}", flush=True)


if __name__ == "__main__":
    main()
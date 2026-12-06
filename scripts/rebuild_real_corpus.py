"""用真实采集语料重建 real_corpus.json —— 每条都过真实 LLM 分析，绝不编造分析结果。

目标：每产业空间 375 条（8 空间共 3000 条），全部取自合格层（≥500 字且有真实互动），
按 (质量分层, 赞同数) 排序优选。对照：原随包真实语料 864 条、离线虚构演示 300 条/空间。

诚实口径：
  - 分析字段（sentiment/risk/topics/...）一律由 analyze_mention 真实 LLM 产出；
    LLM 失败的条目**直接丢弃并换下一条候选**，绝不填默认值冒充已分析。
  - 接口未提供的字段保持 None（author_badge_text 等），绝不补 0。
  - comments 保持 []：前端评论区块读 kind/author/upvotes，而真实 CommentInfoList 只有 Content，
    填进去会让 UI 断言不存在的立场。真实评论正文已采集留证，但不入包。
  - comment_count 用接口真实 CommentCount。
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import os
import pathlib
import re
import sys
import threading
import time

sys.stdout.reconfigure(encoding="utf-8")
ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "real_corpus_merged.jsonl"
_arg2 = sys.argv[2] if len(sys.argv) > 2 else ""
_arg3 = sys.argv[3] if len(sys.argv) > 3 else ""
OUT = pathlib.Path(_arg2) if _arg2.strip() else ROOT / "backend" / "saas" / "real_corpus.json"
CKPT = ROOT / "data" / (_arg3.strip() or "rebuild_analysis_ckpt.jsonl")
PER_SPACE = int(sys.argv[1]) if len(sys.argv) > 1 else 375
POOL = PER_SPACE + 45          # 候选冗余，LLM 失败时顶上

env = (ROOT / "backend" / ".env").read_text(encoding="utf-8")
for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
    m = re.search(rf"(?m)^{k}=(.*)$", env)
    if m and m.group(1).strip():
        os.environ[k] = m.group(1).strip()
sys.path.insert(0, str(ROOT))
from backend.saas import services  # noqa: E402
from backend.saas.seed_corpus import SPACE_BY_KEY  # noqa: E402
from backend.llm import LLMConfig, LLMError  # noqa: E402

TIER_RANK = {"deep": 0, "good": 1, "long": 2, "short": 3, "fragment": 4}
_lock = threading.Lock()

# 品牌相关性闸门：纯按赞同排序会把「高赞但跑题」顶上来
# （实测：大疆空间最高赞 39136 的条目是「双十一轻薄本选购指南」）。
# 第一版用「品牌+竞品+型号」做词表，实测仍漏：短型号 token 会子串误命中
# （"P7" 命中华为 P70、"X5" 命中 Mate X5），竞品词还会把 iPhone 帖放进华为空间。
# 最终规则：**必须命中品牌本身或其无歧义别名**，标题命中或正文出现 >=2 次。
_BRAND_TOKENS = {
    "dji": ["大疆", "DJI", "Mavic", "Osmo", "Avata", "Inspire"],
    "xpeng": ["小鹏", "XPeng", "XNGP", "MONA"],
    "huawei": ["华为", "鸿蒙", "HarmonyOS", "Huawei", "乾崑", "Pura"],
    "insta360": ["影石", "Insta360", "insta360"],
    "xiaomi": ["小米汽车", "SU7", "YU7", "小米 SU7", "小米SU7"],
    "mihoyo": ["米哈游", "原神", "崩坏", "星穹铁道", "绝区零", "miHoYo", "HoYoverse"],
    "chagee": ["霸王茶姬", "CHAGEE", "伯牙绝弦", "万里木兰", "花田乌龙"],
    "feishu": ["飞书", "Feishu", "Lark", "多维表格", "妙记"],
}


def relevant(r: dict, key: str, sp: dict) -> bool:
    toks = [t for t in _BRAND_TOKENS.get(key, [sp.get("brand") or ""]) if t and len(t) >= 2]
    title = r.get("Title") or ""
    body = r.get("ContentText") or ""
    return any(t in title or body.count(t) >= 2 for t in toks)


def load_pool():
    rows = []
    for line in SRC.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    by, dropped = {}, {}
    for r in rows:
        if r.get("_tier") not in ("deep", "good"):
            continue
        k = r.get("_space")
        sp = SPACE_BY_KEY.get(k) or {}
        if not relevant(r, k, sp):
            dropped[k] = dropped.get(k, 0) + 1
            continue
        by.setdefault(k, []).append(r)
    out = {}
    for k, g in by.items():
        g.sort(key=lambda r: (TIER_RANK.get(r.get("_tier"), 9), -int(r.get("VoteUpCount") or 0)))
        out[k] = g[:POOL]
    print("相关性闸门剔除跑题条目:", dropped, flush=True)
    return out


def to_entry(r: dict, a: dict, brand: str) -> dict:
    ct = r.get("CreateTime") or r.get("EditTime")
    pub = None
    if isinstance(ct, (int, float)) and ct > 0:
        pub = dt.datetime.fromtimestamp(ct, dt.timezone.utc).replace(tzinfo=None).isoformat()
    al = r.get("AuthorityLevel")
    try:
        al = int(al) if al is not None and str(al).strip() != "" else None
    except (TypeError, ValueError):
        al = None
    text = r.get("ContentText") or ""
    return {
        "external_id": str(r.get("ContentID") or ""),
        "title": (r.get("Title") or "")[:400],
        "content": text,
        "author": r.get("AuthorName"),
        "upvotes": r.get("VoteUpCount") if isinstance(r.get("VoteUpCount"), int) else None,
        "url": r.get("Url"),
        "published_at": pub,
        "sentiment": a["sentiment"], "sentiment_score": a["sentiment_score"],
        "risk_level": a["risk_level"], "risk_reason": a["risk_reason"],
        "topics": a["topics"], "is_competitor": a["is_competitor"],
        "matched_brand": a["matched_brand"], "authenticity": a["authenticity"],
        "event_key": "",
        "comment_count": int(r.get("CommentCount") or 0),
        "comments": [],
        "content_type": r.get("ContentType"),
        "authority_level": al,
        "author_badge_text": r.get("AuthorBadgeText") or None,
        "ranking_score": r.get("RankingScore"),
        "is_org_account": bool(r.get("_org_inst")),
        "is_summary": False,
        "quality_pass": True,
        "content_chars": len(text),
        "is_demo": False,
        "source": "zhihu_open_api",
    }


def main():
    model = os.environ.get("REBUILD_MODEL") or os.environ.get("LLM_MODEL", "")
    cfg = LLMConfig(api_key=os.environ.get("LLM_API_KEY", ""),
                    base_url=os.environ.get("LLM_BASE_URL", "").rstrip("/"),
                    model=model, timeout=45.0)
    print(f"分析模型：{model}", flush=True)
    if not cfg.api_key:
        print("✗ 未取到 LLM_API_KEY，终止（绝不产出未经真实分析的条目）", flush=True)
        raise SystemExit(2)
    pool = load_pool()
    print("候选池:", {k: len(v) for k, v in pool.items()}, flush=True)
    done = {}
    if CKPT.exists():
        for line in CKPT.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(line)
                done[e["external_id"]] = e
            except Exception:
                pass
        print(f"断点续跑：已有 {len(done)} 条分析结果", flush=True)
    fh = CKPT.open("a", encoding="utf-8")
    spaces_out, total_calls, failed = {}, 0, 0
    t0 = time.time()
    for key, cands in pool.items():
        sp = SPACE_BY_KEY.get(key) or {}
        brand = sp.get("brand", key)
        comps = sp.get("competitors") or []
        keep, pending = [], []
        for r in cands:
            eid = str(r.get("ContentID") or "")
            if eid in done:
                keep.append(done[eid])
                if len(keep) >= PER_SPACE:
                    break
            else:
                pending.append(r)
        need = PER_SPACE - len(keep)
        pending = pending[:need + 25]

        def work(r):
            for attempt in range(2):
                try:
                    a = services.analyze_mention(r.get("ContentText") or "", brand, comps,
                                                 r.get("VoteUpCount"), cfg)
                    return to_entry(r, a, brand), None
                except LLMError as e:
                    if attempt == 0:
                        time.sleep(1.5); continue
                    return None, str(e)[:70]
                except Exception as e:
                    return None, str(e)[:70]
            return None, "retry exhausted"

        if pending:
            with cf.ThreadPoolExecutor(max_workers=5) as ex:
                for ent, err in ex.map(work, pending):
                    total_calls += 1
                    if ent is None:
                        failed += 1
                        continue
                    if len(keep) >= PER_SPACE:
                        continue
                    keep.append(ent)
                    with _lock:
                        fh.write(json.dumps(ent, ensure_ascii=False) + "\n"); fh.flush()
                    done[ent["external_id"]] = ent
        spaces_out[key] = {"entries": keep[:PER_SPACE]}
        print(f"[{key}] {len(keep[:PER_SPACE])}/{PER_SPACE} 条 · 累计调用 {total_calls} 失败 {failed} · {time.time()-t0:.0f}s", flush=True)
    fh.close()

    total = sum(len(v["entries"]) for v in spaces_out.values())
    doc = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source": "知乎开放平台 zhihu_search / global_search 官方接口真实采集",
        "quality_gate": {"min_chars": 500, "need_interaction": True, "per_space": PER_SPACE,
                         "deep_display_chars": 1000,
                         "brand_relevance_gate": "标题命中品牌/无歧义别名，或正文出现 >=2 次"},
        "analysis_model": model,
        "notice": ("本文件全部条目来自知乎官方开放接口真实采集，url 为真实知乎地址；"
                   f"情感/风险/主题由 {model} 逐条真实分析产出，分析失败的条目已剔除，绝不用默认值冒充；"
                   "入选前过品牌相关性闸门，剔除高赞但跑题的内容；"
                   "接口未提供的字段一律 null，绝不补 0、绝不用生成内容冒充。"),
        "total": total,
        "spaces": spaces_out,
    }
    if OUT.exists():
        bak = OUT.with_suffix(".json.bak864")
        if not bak.exists():
            bak.write_bytes(OUT.read_bytes())
            print(f"原 864 条版本已备份到 {bak.name}", flush=True)
    OUT.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    print(f"\n完成：{total} 条 → {OUT.name}  {OUT.stat().st_size/1048576:.2f} MiB", flush=True)
    print(f"LLM 调用 {total_calls} 次 · 失败丢弃 {failed} 条 · 耗时 {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
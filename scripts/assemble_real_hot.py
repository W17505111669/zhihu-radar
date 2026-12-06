"""装配随包**真实**热榜语料：hot_list 话题 + question_answers 真实回答 → backend/saas/real_hot.json。

为什么需要这一步：
  离线演示入口原先吐 100 条**原创虚构**热榜话题（每条 20 条虚构观点）。换成真实数据后，
  热榜必须来自官方接口，且**接口没给的字段一律缺省并标注「未返回」，绝不补 0**。

实测字段清单（data/real_hot_topics.json 的 field_inventory，30/30）：
  hot_list 只返回 Title / Url / ThumbnailUrl / Summary。
  **没有 Heat、没有极化度、没有分类、没有关联品牌。**
  question_answers 只返回 ContentType / ContentToken / Url / Summary（150/150）。
  **没有回答作者、没有赞同、没有评论数、没有立场标签。**

所以本装配器：
  - heat / polarization / category / related_brands 一律不写值（留 None / 空），由前端印「未返回」；
  - 观点的 author / upvotes / comment_count 一律 None，**绝不编作者、绝不补 0**；
  - 观点正文是接口给的 ~200 字**摘要**，故 is_summary=True，前端必须标明「摘要」而非全文；
  - 情感 / 风险 / 真实性走 services.analyze_mention —— 与全站**同一套 rubric**（authenticity.py），
    并显式标注为大模型判定。分析失败的观点**直接丢弃**并如实计数，绝不填默认值冒充已分析。

用法：
  ./.venv/Scripts/python.exe -I scripts/assemble_real_hot.py --dry-run      # 只装配，不调大模型
  ./.venv/Scripts/python.exe -I scripts/assemble_real_hot.py --workers 6    # 装配 + 判定（断点续跑）
  ./.venv/Scripts/python.exe -I scripts/assemble_real_hot.py --apply-only   # 用已有 ckpt 重放，零调用

绝不打印任何凭证值。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import pathlib
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# -I 会连带忽略 PYTHONIOENCODING，Windows 控制台默认 GBK 会在「✓」上 UnicodeEncodeError。
# 直接在进程内重设，别依赖调用方设环境变量。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

# LLMConfig.from_env() 只读 os.environ，不自己加载 .env —— 与 backend/saas/config.py 同一约定。
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / "backend" / ".env")

from backend.llm import LLMConfig, LLMError  # noqa: E402

TOPICS = ROOT / "data" / "real_hot_topics.json"
ANSWERS = ROOT / "data" / "real_hot_answers.json"
OUT = ROOT / "backend" / "saas" / "real_hot.json"
CKPT = ROOT / "data" / "real_hot_judged.json"

NOTICE = ("真实热榜语料：话题来自知乎开放平台 hot_list 官方接口，观点来自 question_answers 官方接口，"
          "链接均为真实知乎地址。接口未返回热度、极化度、关联品牌，"
          "也未返回回答作者、赞同数、评论数 —— 这些字段一律留空并标注「未返回」，不代表 0。"
          "观点正文是接口提供的摘要（非全文）。情感/风险/真实性为大模型判定，非知乎官方标记。")
# 注意：本串会原样进前端 textContent，**不要写 Markdown 粗体**（会印出字面星号）。

# 接口未提供的字段，逐项写进随包文件，供前端与文档同源引用（别让前端各写一份）
# category 不在此列：接口确实不返回话题分类，但我们把全部热榜条目归入**自建**的「知乎热榜」桶，
# 与 POST /hot-topics/refresh 同口径 —— 那是我们的分桶标签，不是声称接口给了分类。
MISSING_TOPIC_FIELDS = ["heat", "polarization", "related_brands"]
MISSING_OPINION_FIELDS = ["author", "upvotes", "comment_count", "published_at", "stance_official"]


def _load(p: pathlib.Path) -> dict:
    if not p.exists():
        raise SystemExit(f"缺少采集文件 {p.relative_to(ROOT)}；先跑 hot_list / question_answers 采集。")
    return json.loads(p.read_text(encoding="utf-8"))


def build_topics() -> list[dict]:
    """按 question_url 把回答挂回话题。匹配不上的话题保留（观点为空），绝不编观点。"""
    tdoc, adoc = _load(TOPICS), _load(ANSWERS)
    by_url: dict[str, dict] = {}
    for it in adoc.get("items", []):
        u = (it.get("question_url") or "").strip()
        if u:
            by_url[u] = it
    out = []
    for it in tdoc.get("items", []):
        url = (it.get("Url") or "").strip()
        title = (it.get("Title") or "").strip()
        if not title or not url:
            continue
        hit = by_url.get(url) or {}
        ops = []
        for a in hit.get("answers", []):
            tok = str(a.get("ContentToken") or "").strip()
            body = (a.get("Summary") or "").strip()
            aurl = (a.get("Url") or "").strip()
            if not tok or not body or not aurl:
                continue
            ops.append({
                "external_id": tok,                 # 接口 ContentToken：真实外部 ID，不是 corpus- 前缀
                "title": title[:400],
                "content": body,
                "url": aurl,                        # 真实知乎回答链接，绝不伪造
                "content_type": a.get("ContentType"),
                "is_summary": True,                 # 接口给的是摘要，不是全文
                # 接口未返回 —— 一律 None，绝不补 0、绝不编作者
                "author": None, "upvotes": None, "comment_count": None, "published_at": None,
                "analyzed": False,
            })
        out.append({
            "title": title[:400], "url": url, "summary": (it.get("Summary") or "").strip(),
            "thumbnail": it.get("ThumbnailUrl"),
            # 接口未返回热度/极化度/关联品牌 —— 留 None/空，前端印「未返回」。
            # category 是我们自建的分桶标签（与 /hot-topics/refresh 一致），不是接口字段。
            "heat": None, "polarization": None, "category": "知乎热榜", "related_brands": [],
            "opinions": ops,
        })
    return out


def judge_all(topics: list[dict], cfg: LLMConfig, workers: int) -> tuple[int, int]:
    """对全部观点跑全站同一套 analyze_mention。断点续跑按 ContentToken 去重。"""
    from backend.saas.services import analyze_mention

    done: dict[str, dict] = {}
    if CKPT.exists():
        try:
            done = {r["external_id"]: r for r in json.loads(CKPT.read_text(encoding="utf-8"))}
        except (OSError, ValueError, KeyError):
            done = {}
    todo = [o for t in topics for o in t["opinions"] if o["external_id"] not in done]
    print(f"待判 {len(todo)} 条（已判 {len(done)}）｜模型 {cfg.model}｜并发 {workers}", flush=True)
    if not todo:
        return 0, 0
    lock = threading.Lock()
    ok = bad = 0
    t0 = time.time()

    def one(o: dict) -> None:
        nonlocal ok, bad
        try:
            # 热榜话题不属于任何单一品牌：brand 用「全网热榜」，竞品空，赞同 None（接口未返回）
            a = analyze_mention(o["content"], "全网热榜", [], None, cfg)
            rec = {"external_id": o["external_id"], "ok": True, **a}
        except Exception as e:      # 含 LLMError —— 任何失败都不填默认值冒充已分析
            rec = {"external_id": o["external_id"], "ok": False, "error": str(e)[:200]}
        with lock:
            done[o["external_id"]] = rec
            ok += 1 if rec["ok"] else 0
            bad += 0 if rec["ok"] else 1
            n = ok + bad
            if n % 20 == 0 or n == len(todo):
                CKPT.write_text(json.dumps(list(done.values()), ensure_ascii=False), encoding="utf-8")
                print(f"  {n}/{len(todo)}  成功 {ok} 失败 {bad}  {time.time() - t0:.0f}s", flush=True)

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    CKPT.write_text(json.dumps(list(done.values()), ensure_ascii=False), encoding="utf-8")
    return ok, bad


def apply_judgments(topics: list[dict]) -> tuple[int, int]:
    """把判定结果写回观点。**失败的直接丢弃**，绝不填默认值冒充已分析。"""
    done: dict[str, dict] = {}
    if CKPT.exists():
        try:
            done = {r["external_id"]: r for r in json.loads(CKPT.read_text(encoding="utf-8"))}
        except (OSError, ValueError, KeyError):
            done = {}
    kept = dropped = 0
    for t in topics:
        ops = []
        for o in t["opinions"]:
            r = done.get(o["external_id"])
            if not r or not r.get("ok"):
                dropped += 1
                continue
            # 证据必须是正文连续子串；对不上的逐条剔除，绝不留改写过的「证据」
            ev = [e for e in (r.get("ad_evidence") or []) if e and e in o["content"]]
            ratio = r.get("ad_ratio")
            if ratio and ratio > 0 and not ev:
                dropped += 1
                continue
            ops.append({**o, "analyzed": True,
                        "sentiment": r["sentiment"], "sentiment_score": r["sentiment_score"],
                        "risk_level": r["risk_level"], "risk_reason": r.get("risk_reason") or "",
                        "topics": r.get("topics") or [], "authenticity": r["authenticity"],
                        "ad_ratio": ratio, "ad_evidence": ev,
                        "has_ad_component": bool(r.get("has_ad_component")),
                        "authenticity_reason": r.get("authenticity_reason") or ""})
            kept += 1
        t["opinions"] = ops
        t["opinion_count"] = len(ops)
    return kept, dropped


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--model", default="qwen-max")
    ap.add_argument("--dry-run", action="store_true", help="只装配，不调大模型（观点 analyzed=False）")
    ap.add_argument("--apply-only", action="store_true", help="用已有 ckpt 重放，零调用")
    a = ap.parse_args()

    topics = build_topics()
    n_ops = sum(len(t["opinions"]) for t in topics)
    print(f"话题 {len(topics)} 条｜真实回答 {n_ops} 条｜接口未返回字段："
          f"话题 {MISSING_TOPIC_FIELDS}｜观点 {MISSING_OPINION_FIELDS}", flush=True)

    if not a.dry_run and not a.apply_only:
        cfg = LLMConfig.from_env()
        cfg = LLMConfig(api_key=cfg.api_key, base_url=cfg.base_url, model=a.model)
        if not cfg.enabled:
            raise SystemExit("未配置大模型 Key；用 --dry-run 只装配，或 --apply-only 重放。")
        judge_all(topics, cfg, a.workers)

    kept, dropped = (0, n_ops) if a.dry_run else apply_judgments(topics)
    doc = {
        "generated_at": _load(TOPICS).get("fetched_at", ""),
        "source": "知乎开放平台 hot_list + question_answers 官方接口真实采集",
        "notice": NOTICE,
        "missing_topic_fields": MISSING_TOPIC_FIELDS,
        "missing_opinion_fields": MISSING_OPINION_FIELDS,
        "topic_field_inventory": _load(TOPICS).get("field_inventory", {}),
        "answer_field_inventory": _load(ANSWERS).get("answer_field_inventory", {}),
        "analysis_model": None if a.dry_run else a.model,
        "analysis_rubric": "backend/saas/authenticity.py（与全站同一套；档位由代码按 ad_ratio 阈值判）",
        "total": len(topics),
        "opinions_total": kept,
        "opinions_dropped_unanalyzed": dropped,
        "real_url_topics": sum(1 for t in topics if "zhihu.com" in (t["url"] or "")),
        "real_url_opinions": sum(1 for t in topics for o in t["opinions"] if "zhihu.com" in (o["url"] or "")),
        "topics": topics,
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"✓ 写出 {OUT.relative_to(ROOT)}｜话题 {len(topics)}｜已判定观点 {kept}｜"
          f"丢弃未判定 {dropped}｜真实链接 话题 {doc['real_url_topics']}/{len(topics)} "
          f"观点 {doc['real_url_opinions']}/{kept}", flush=True)


if __name__ == "__main__":
    main()
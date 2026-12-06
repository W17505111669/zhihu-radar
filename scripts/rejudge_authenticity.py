"""重判真实语料的「真实性」档位（软广/水军/反串），口径 = 比例 + 原文证据。

【为什么要有这个脚本】
随包快照 real_corpus.json 的 analysis_model 是 qwen4-max（已经是强模型），
却把 1050/2959 = 35% 判成 suspected_ad。问题不在模型能力，在 services.py 里那一行判据：
    「明显恰饭软广/带货话术 → suspected_ad；…有真实使用细节 → real_user」
「带货话术」没有边界（提一句价格就命中），而 real_user 反过来要求「有实测细节」，
于是几百字的真实观点吐槽被推到软广那侧。换更强的模型不改标准，结果不会变好。

【新口径】
模型只负责两件事：估「推广内容占全文有效篇幅的比重」ad_ratio，并**逐字摘录**原文证据。
档位由本脚本按阈值判定 —— 所以以后调阈值不必再花一次大模型额度。
    ad_ratio >= AD_THRESHOLD          → suspected_ad
    SOFT_THRESHOLD <= ratio < AD      → real_user（附「含推广成分」软标，不降级）
    ratio < SOFT_THRESHOLD            → 尊重模型给的 sarcasm / suspected_troll / real_user
rubric 与提示词由 3 份独立草案经逐条对抗证伪后合成，见 data/adrubric_final.json。

【失败一律如实降级】
调用失败 / JSON 不合法 / 证据对不上原文的条目**保留旧标签**并单独计数上报，
绝不填默认值冒充已重判（与 run_monitor 的「分析失败直接丢弃」同一条自律）。

用法：
    python scripts/rejudge_authenticity.py --sample            # 41 条抽样试跑
    python scripts/rejudge_authenticity.py --all --workers 8   # 全量 2959 条
    python scripts/rejudge_authenticity.py --all --apply       # 重判并写回快照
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

# LLMConfig.from_env() 只读 os.environ，不自己加载 .env —— 与 backend/saas/config.py 同一约定，
# 这里必须先 load_dotenv，否则独立跑脚本时 cfg.enabled 恒 False。**绝不打印任何凭证值。**
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / "backend" / ".env")

from backend.llm import LLMConfig, LLMError, chat_json  # noqa: E402

RUBRIC = ROOT / "data" / "adrubric_final.json"
CORPUS = ROOT / "backend" / "saas" / "real_corpus.json"
SAMPLE = ROOT / "data" / "adrubric_sample.json"
OUTDIR = ROOT / "data"

_lock = threading.Lock()


def split_prompt(prompt: str) -> tuple[str, str]:
    """rubric 文本 = 系统指令 + 末尾的待判读占位段。按分隔句切开。"""
    marker = "现在判读下面这条内容"
    i = prompt.index(marker)
    return prompt[:i].rstrip(), prompt[i:]


def build_user(tail: str, it: dict) -> str:
    return (tail.replace("{title}", str(it.get("title") or ""))
                .replace("{author}", str(it.get("author") or ""))
                .replace("{is_org_account}", str(bool(it.get("is_org_account"))))
                .replace("{author_badge_text}", str(it.get("author_badge_text") or ""))
                .replace("{content}", str(it.get("content") or "")))


def decide(ratio: float, model_label: str, ad_th: float, soft_th: float) -> tuple[str, bool]:
    """档位由代码定，不由模型的 authenticity 字段定（模型只估比例）。"""
    if ratio >= ad_th:
        return "suspected_ad", True
    if ratio >= soft_th:
        # 夹带推广但主体真实：仍算真实用户，只附软标。sarcasm/troll 若有明确判据则保留。
        return (model_label if model_label in ("sarcasm", "suspected_troll") else "real_user"), True
    return (model_label if model_label in ("sarcasm", "suspected_troll", "real_user") else "real_user"), False


def judge_one(it: dict, system: str, tail: str, cfg: LLMConfig, ad_th: float, soft_th: float) -> dict:
    eid = str(it.get("external_id"))
    content = str(it.get("content") or "")
    t0 = time.time()
    # 抽样文件把旧标签放在 current_label（避免与待写回的 authenticity 混淆），全量走 authenticity。
    rec = {"external_id": eid, "author": it.get("author"),
           "old_label": it.get("authenticity") or it.get("current_label")}
    old = rec["old_label"]
    try:
        d = chat_json(system, build_user(tail, it), cfg, temperature=0.1)
    except Exception as e:                                  # noqa: BLE001 - 失败如实记录，绝不猜
        rec.update(ok=False, error=f"{type(e).__name__}: {str(e)[:160]}",
                   final_label=old, ms=int((time.time() - t0) * 1000))
        return rec
    try:
        ratio = round(float(d.get("ad_ratio")), 2)
    except (TypeError, ValueError):
        rec.update(ok=False, error="ad_ratio 非数值", final_label=old,
                   ms=int((time.time() - t0) * 1000))
        return rec
    if not 0.0 <= ratio <= 1.0:
        rec.update(ok=False, error=f"ad_ratio 越界 {ratio}", final_label=old,
                   ms=int((time.time() - t0) * 1000))
        return rec
    ev = [str(x) for x in (d.get("ad_evidence") or []) if isinstance(x, str)][:3]
    # rubric 硬要求：证据必须是原文**连续子串**。模型改写/翻译/拼接的引用一律剔除 ——
    # 存进去等于让前端展示一句「原文里根本没有」的话，那是我们替模型编证据。
    bad_ev = [x for x in ev if x and x not in content]
    good_ev = [x for x in ev if x and x in content]
    label, soft = decide(ratio, str(d.get("authenticity") or "real_user"), ad_th, soft_th)
    if ratio > 0 and not ev:
        rec.update(ok=False, error="ratio>0 但无证据（rubric 视为无效）",
                   final_label=old, ad_ratio=ratio,
                   ms=int((time.time() - t0) * 1000))
        return rec
    if ratio > 0 and not good_ev:
        # 剔除改写引用后一条都不剩 → 判定不可复核，保留旧标签并计入失败，绝不硬采信。
        rec.update(ok=False, error="证据全部非原文逐字（模型改写），判为无效",
                   final_label=old, ad_ratio=ratio, evidence_mismatch=bad_ev,
                   ms=int((time.time() - t0) * 1000))
        return rec
    rec.update(ok=True, ad_ratio=ratio, ad_evidence=good_ev, evidence_mismatch=bad_ev,
               model_label=d.get("authenticity"), reason=d.get("authenticity_reason"),
               final_label=label, has_ad_component=soft,
               ms=int((time.time() - t0) * 1000))
    return rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--model", default="")
    ap.add_argument("--apply", action="store_true", help="把重判结果写回 real_corpus.json")
    ap.add_argument("--tag", default="run")
    ap.add_argument("--retry-from", default="",
                    help="只重跑上一轮明细里 ok=False 的条目（网络抖动/429），并与该明细合并后再写回")
    ap.add_argument("--retry-unverified", action="store_true",
                    help="配合 --retry-from：只重跑「全部证据都非原文逐字」的条目（剔除改写引用后无证据可复核）")
    ap.add_argument("--apply-only", default="",
                    help="不调大模型，只把已有明细按当前校验规则重新写回快照（修写回逻辑后用）")
    a = ap.parse_args()

    rub = json.loads(RUBRIC.read_text(encoding="utf-8"))
    ad_th, soft_th = float(rub["ad_threshold"]), float(rub["soft_threshold"])
    system, tail = split_prompt(rub["prompt"])

    cfg = LLMConfig.from_env()
    if a.model:
        cfg = LLMConfig(api_key=cfg.api_key, base_url=cfg.base_url, model=a.model)
    if not cfg.enabled:
        print("✗ 未配置 LLM_API_KEY，无法重判")
        return 2

    doc = json.loads(CORPUS.read_text(encoding="utf-8"))
    if a.sample:
        items = json.loads(SAMPLE.read_text(encoding="utf-8"))
    else:
        items = [dict(x, _space=k) for k, v in doc["spaces"].items() for x in v["entries"]]
    if a.limit:
        items = items[:a.limit]

    prev: list[dict] = []
    if a.apply_only:
        # 零调用重放：items 置空 → 线程池不跑任何任务，合并阶段把整份明细接回 out。
        prev = json.loads((OUTDIR / a.apply_only).read_text(encoding="utf-8"))["items"]
        items = []
        print(f"仅写回模式：读入明细 {len(prev)} 条，不调用大模型")
    elif a.retry_from:
        prev = json.loads((OUTDIR / a.retry_from).read_text(encoding="utf-8"))["items"]
        if a.retry_unverified:
            retry_ids = {r["external_id"] for r in prev
                         if r.get("evidence_mismatch")
                         and len(r["evidence_mismatch"]) == len(r.get("ad_evidence") or [])}
            print(f"复核重试：全部证据非原文逐字的 {len(retry_ids)} 条")
        else:
            retry_ids = {r["external_id"] for r in prev if not r.get("ok")}
            print(f"重试模式：上一轮失败 {len(retry_ids)} 条，本轮只跑这些")
        items = [x for x in items if str(x.get("external_id")) in retry_ids]
        # 快照已被上一轮写回，直接读它会把「新标签」当成旧标签。
        # 重试时的「失败保留旧标签」必须指**最初的**标签，所以从上一轮明细里取回来。
        orig = {r["external_id"]: r.get("old_label") for r in prev}
        for x in items:
            x["authenticity"] = orig.get(str(x.get("external_id"))) or x.get("authenticity")

    print(f"模型 {cfg.model} ｜ 待判 {len(items)} 条 ｜ 并发 {a.workers} ｜ 阈值 软标{soft_th} / 软广{ad_th}")
    out: list[dict] = []
    t0 = time.time()
    done = 0
    with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(judge_one, it, system, tail, cfg, ad_th, soft_th): it for it in items}
        for fu in cf.as_completed(futs):
            r = fu.result()
            r["space"] = futs[fu].get("_space")
            with _lock:
                out.append(r)
                done += 1
                if done % 25 == 0 or done == len(items):
                    el = time.time() - t0
                    print(f"  {done}/{len(items)}  已用 {el:.0f}s  "
                          f"预计剩余 {el/done*(len(items)-done):.0f}s", flush=True)

    if prev:
        # 本轮结果覆盖同 id 的旧记录，其余（上一轮已成功的）原样保留 —— 合并后才是完整快照口径。
        done_ids = {r["external_id"] for r in out}
        out = out + [r for r in prev if r["external_id"] not in done_ids]

    ok = [r for r in out if r.get("ok")]
    bad = [r for r in out if not r.get("ok")]
    from collections import Counter
    print(f"\n成功 {len(ok)} ｜ 失败 {len(bad)}（失败保留旧标签，绝不填默认值）")
    if bad:
        print("失败原因:", dict(Counter(r.get("error", "?")[:40] for r in bad)))
    print("旧标签:", dict(Counter(r["old_label"] for r in out)))
    print("新标签:", dict(Counter(r["final_label"] for r in out)))
    print("含推广成分软标:", sum(1 for r in ok if r.get("has_ad_component")))
    print("证据对不上原文:", sum(1 for r in ok if r.get("evidence_mismatch")))
    if ok:
        ms = sorted(r["ms"] for r in ok)
        print(f"单条延迟 中位 {ms[len(ms)//2]}ms / P90 {ms[int(len(ms)*0.9)]}ms / 最大 {ms[-1]}ms")
        print(f"总墙钟 {time.time()-t0:.0f}s")
    shift = Counter((r["old_label"], r["final_label"]) for r in ok if r["old_label"] != r["final_label"])
    print("改判流向:", {f"{k[0]}→{k[1]}": v for k, v in shift.most_common()})

    p = OUTDIR / f"rejudge_{a.tag}.json"
    p.write_text(json.dumps({"model": cfg.model, "ad_threshold": ad_th, "soft_threshold": soft_th,
                             "items": out}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("明细 →", p.name)

    if a.apply:
        # 写回一律以**全部**明细为准（含失败项），且证据在写回前再按原文校验一次。
        # 两个真实踩过的坑：
        # ① 只写 ok 项 → 失败项在快照里留着**上一轮**的新标签，「保留旧标签」成了空话；
        # ② 合并上一轮明细时把当时还没剔除的改写引用一起写进来 → 库里出现原文根本没有的句子。
        by = {r["external_id"]: r for r in out}
        n = restored = stripped = 0
        for k, v in doc["spaces"].items():
            for x in v["entries"]:
                r = by.get(str(x.get("external_id")))
                if not r:
                    continue
                content = x.get("content") or ""
                ev = [e for e in (r.get("ad_evidence") or []) if e and e in content]
                stripped += len(r.get("ad_evidence") or []) - len(ev)
                ratio = r.get("ad_ratio")
                usable = r.get("ok") and not (ratio and ratio > 0 and not ev)
                if not usable:
                    # 不可复核 → 退回**最初**标签，并清空比例口径（NULL = 未按新口径判过）。
                    x["authenticity"] = r.get("old_label") or x.get("authenticity")
                    x["ad_ratio"] = None
                    x["ad_evidence"] = []
                    x["has_ad_component"] = False
                    x["authenticity_reason"] = ""
                    restored += 1
                    continue
                x["authenticity"] = r["final_label"]
                x["ad_ratio"] = ratio
                x["ad_evidence"] = ev
                x["has_ad_component"] = bool(r.get("has_ad_component"))
                x["authenticity_reason"] = r.get("reason") or ""
                n += 1
        # **绝不覆盖 analysis_model**：那一列记的是「情感/风险/危机等主分析由哪个模型产出」，
        # 本脚本只重判真实性一列。写成 cfg.model 会把整份快照的分析模型改口径，
        # 让「2959/2959 条由 qwen4-max 分析」这句留证变成假话。重判模型另立字段。
        doc["authenticity_rejudge_model"] = cfg.model
        doc["authenticity_rubric"] = {"ad_threshold": ad_th, "soft_threshold": soft_th,
                                      "method": "推广意群占有效篇幅比重 + 原文逐字证据；档位由代码按阈值判定"}
        CORPUS.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"✓ 已写回快照：按新口径 {n} 条 ｜ 退回原标签 {restored} 条 ｜ 剔除改写引用 {stripped} 句")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
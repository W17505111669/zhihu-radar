"""零额度复算随包真实语料的每一个对外数字，并与留证快照逐字段比对。

为什么需要它：语料从 864 重建到 2679 后，README / 提交说明 / 计划书里的数字
是**手写**的，极易与随包 JSON 脱节。评委按文档数字去点界面，对不上就是硬伤。
本脚本把「文档数字」变成可执行断言：不联网、不读 .env、不调任何接口。

运行：.\\.venv\\Scripts\\python.exe scripts/check_corpus_snapshot.py
退出码 0 = 全部一致；1 = 有字段对不上（会打印差异）。
"""
import json
import statistics
import sys
import datetime as dt
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "backend" / "saas" / "real_corpus.json"
EVIDENCE = ROOT / "docs" / "证据" / "真实语料快照.json"


def _is_zhihu(u: str) -> bool:
    return (u or "").startswith(("https://www.zhihu.com/", "https://zhuanlan.zhihu.com/"))


def recompute() -> dict:
    d = json.loads(CORPUS.read_text(encoding="utf-8"))
    spaces = d["spaces"]
    entries, per = [], {}
    for k, v in spaces.items():
        per[k] = len(v["entries"])
        entries.extend(v["entries"])
    lens = [len(e.get("content") or "") for e in entries]
    return {
        "total": d["total"],
        "unique_external_id": len({e["external_id"] for e in entries}),
        "spaces": per,
        "space_count": len(per),
        "ge500": sum(1 for x in lens if x >= 500),
        "ge1000": sum(1 for x in lens if x >= 1000),
        "chars_mean": round(statistics.mean(lens), 1),
        "chars_max": max(lens),
        "chars_min": min(lens),
        "real_zhihu_url": sum(1 for e in entries if _is_zhihu(e.get("url"))),
        "comments_loaded": sum(len(e.get("comments") or []) for e in entries),
        "posts_with_comments": sum(1 for e in entries if e.get("comments")),
        "comments_total_declared": d["comments_total"],
        "analysis_model": d["analysis_model"],
    }


def main() -> int:
    now = recompute()
    # --write：语料重建后重算留证快照（保留采集台账等非派生字段），随后仍走同一套比对。
    if "--write" in sys.argv:
        old = json.loads(EVIDENCE.read_text(encoding="utf-8")) if EVIDENCE.exists() else {}
        led = {}
        for n in ("real_harvest_state.json", "real_global_state.json", "real_expand_state.json",
                  "real_burn_state.json", "real_burn_global_state.json"):
            p = ROOT / "data" / n
            if p.exists():
                s = json.loads(p.read_text(encoding="utf-8"))
                led[n] = {k: v for k, v in s.items() if isinstance(v, int)}
        doc = json.loads(CORPUS.read_text(encoding="utf-8"))
        snap = {
            "snapshot_at_local": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "corpus_generated_at": doc.get("generated_at"),
            "analysis_model": doc.get("analysis_model"),
            "quality_gate": doc.get("quality_gate"),
            "notice": "本文件由 scripts/check_corpus_snapshot.py --write 现算生成；"
                      "所有条数/字数/链接覆盖均可从随包 backend/saas/real_corpus.json 零额度复算。",
            **now,
            "harvest_ledger_snapshot": led or old.get("harvest_ledger_snapshot", {}),
            "ledger_caveat": "台账为累计调用次数快照；本文件记录的是快照时刻的值，不是后续新增采集的终值。",
        }
        EVIDENCE.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        print("已重算留证快照:", EVIDENCE)
    ev = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    diffs = []
    for k, v in now.items():
        if k not in ev:
            diffs.append(f"{k}: 留证缺该字段（现算 {v}）")
        elif ev[k] != v:
            diffs.append(f"{k}: 留证 {ev[k]} ≠ 现算 {v}")

    # 内部自洽闸门：声明总量 = 各空间之和 = 唯一 external_id 数；链接必须 100%
    if now["total"] != sum(now["spaces"].values()):
        diffs.append(f"total {now['total']} ≠ 各空间之和 {sum(now['spaces'].values())}")
    if now["unique_external_id"] != now["total"]:
        diffs.append("存在重复 external_id（跨空间未去重）")
    if now["real_zhihu_url"] != now["total"]:
        diffs.append(f"真实知乎链接覆盖不是 100%：{now['real_zhihu_url']}/{now['total']}")
    if now["ge500"] != now["total"]:
        diffs.append("质量门槛 min_chars=500 未对全量生效")
    if now["comments_loaded"] != now["comments_total_declared"]:
        diffs.append("comments_total 与评论楼实载条数不符（声明数不得大于实载数）")

    print("现算结果（零 API / 零额度 / 零密钥）：")
    print(json.dumps(now, ensure_ascii=False, indent=2))
    if diffs:
        print("\n✗ 与留证快照不一致：")
        for x in diffs:
            print("  -", x)
        print("\n处置：语料若已重建，请重跑生成本文件的快照逻辑并同步更新对外文档数字。")
        return 1
    print("\n✓ 随包语料与留证快照逐字段一致，文档数字可复核")
    return 0


if __name__ == "__main__":
    sys.exit(main())
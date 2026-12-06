"""V12 验收度量：评委一键登录后的 SQLite 足迹 + 重端点响应字节数 + 懒加载耗时。

    ./.venv/Scripts/python.exe scripts/measure_v12.py [标签]

用独立临时库（%TEMP%/radar_v12_<标签>.db），**绝不碰测试库或生产库**。
任一重端点响应 ≥120 KB 时以非零码退出，可直接当 CI 闸门用。

文档里 V12 那一栏的数字（1.98 MB 首屏增量 / ≈70 ms 懒加载 / 最大单包 90.2 KB）
全部由本脚本实测产出，不是估算。
"""
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

LABEL = sys.argv[1] if len(sys.argv) > 1 else "measure"
dbf = os.path.join(tempfile.gettempdir(), f"radar_v12_{LABEL}.db")
os.environ["DATABASE_URL"] = "sqlite:///" + dbf.replace("\\", "/")
os.environ.setdefault("JWT_SECRET", "v12-measure-secret-key-at-least-32-bytes-x")
os.environ["RATE_LIMIT_PER_MIN"] = "100000"
for s in ("", "-wal", "-shm"):
    if os.path.exists(dbf + s):
        os.remove(dbf + s)

from fastapi.testclient import TestClient  # noqa: E402
from backend.saas.main import app  # noqa: E402

MB = 1048576.0
KB = 1024.0
CAP = 120 * 1024
PATHS = ["/api/v1/intelligence/kols", "/api/v1/intelligence/voc", "/api/v1/hot-topics",
         "/api/v1/intelligence/events", "/api/v1/intelligence/battlecard",
         "/api/v1/mentions?limit=20", "/api/v1/dashboard"]


def dbsize():
    return sum(os.path.getsize(dbf + s) for s in ("", "-wal", "-shm") if os.path.exists(dbf + s))


def main():
    with TestClient(app) as c:
        before = dbsize()
        t0 = time.perf_counter()
        r = c.post("/api/v1/auth/demo-login")
        login_ms = (time.perf_counter() - t0) * 1000
        j = r.json()
        after = dbsize()
        print(f"[{LABEL}] demo-login {r.status_code}  {login_ms:.0f} ms  orgs={len(j['orgs'])} "
              f"corpus_total={j.get('corpus_total')} seeded={j.get('seeded_mentions', 'n/a')}")
        print(f"[{LABEL}] SQLite  before={before/MB:.2f} MB  after={after/MB:.2f} MB  "
              f"delta={(after-before)/MB:.2f} MB")
        tok = j["token"]
        H = {"Authorization": f"Bearer {tok}", "X-Org-Id": str(j["org_id"])}
        print(f"[{LABEL}] --- 首屏（大疆）默认响应体积 ---")
        worst = 0
        for p in PATHS:
            rr = c.get(p, headers=H)
            n = len(rr.content)
            worst = max(worst, n)
            print(f"  {p:42s} {rr.status_code} {n:>9,d} B {n/KB:8.1f} KB"
                  + ("  ✗ >120KB" if n >= CAP else ""))
        # 懒加载：切到第二个空间，量增量与耗时
        o2 = [o for o in j["orgs"] if o["name"].startswith("小鹏")][0]["id"]
        H2 = {"Authorization": f"Bearer {tok}", "X-Org-Id": str(o2)}
        b2 = dbsize()
        t1 = time.perf_counter()
        c.get("/api/v1/mentions?limit=1", headers=H2)
        lazy_ms = (time.perf_counter() - t1) * 1000
        a2 = dbsize()
        cnt = c.get("/api/v1/mentions?limit=1", headers=H2).json().get("total")
        print(f"[{LABEL}] 懒加载小鹏：{lazy_ms:.0f} ms  total={cnt}  "
              f"SQLite +{(a2-b2)/MB:.2f} MB（累计 {(a2-before)/MB:.2f} MB）")
        print(f"[{LABEL}] --- 小鹏空间默认响应体积 ---")
        for p in PATHS[:5]:
            rr = c.get(p, headers=H2)
            n = len(rr.content)
            worst = max(worst, n)
            print(f"  {p:42s} {rr.status_code} {n:>9,d} B {n/KB:8.1f} KB"
                  + ("  ✗ >120KB" if n >= CAP else ""))
        # 非法分页参数不许击穿瘦身（SQLite 的 LIMIT 为负 = 无上限）
        neg = c.get("/api/v1/mentions?limit=-1", headers=H)
        print(f"[{LABEL}] ?limit=-1 → {len(neg.json()['items'])} 条 / {len(neg.content):,d} B"
              + ("  ✗ 分页钳制失效" if len(neg.content) >= CAP else "  ✓ 已钳制"))
        worst = max(worst, len(neg.content))
        # 全部 9 空间都逛一遍后的总体积（对照 V11 的 61.17 MB）
        for o in j["orgs"]:
            c.get("/api/v1/mentions?limit=1",
                  headers={"Authorization": f"Bearer {tok}", "X-Org-Id": str(o["id"])})
        print(f"[{LABEL}] 九空间全部懒加载后 SQLite delta={(dbsize()-before)/MB:.2f} MB")
        t2 = time.perf_counter()
        ov = c.get("/api/v1/orgs/overview", headers=H)
        ov_ms = (time.perf_counter() - t2) * 1000
        print(f"[{LABEL}] /orgs/overview {ov.status_code} {len(ov.content)/KB:.1f} KB  {ov_ms:.1f} ms")
        if ov.status_code == 200:
            d = ov.json()
            print("   " + str({k: d.get(k) for k in ("total_spaces", "total_mentions", "total_long",
                                                     "total_deep", "total_comments", "total_hot_topics")}))
        ok = worst < CAP
        print(f"[{LABEL}] 最大单包 {worst/KB:.1f} KB → {'✓ 全部 <120KB' if ok else '✗ 仍有超标'}")
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
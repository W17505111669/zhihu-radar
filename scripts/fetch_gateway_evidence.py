"""从 CloudBase 网关访问日志（CLS）取**真实流量证据**，落成随包 JSON。

为什么这条证据比自测脚本更硬：
  `scripts/verify_public.py` 是「我自己造请求自己验」；网关访问日志是**平台侧记录的真实到达流量**，
  包含真实浏览器（评委/作者本人）打开页面时发出的请求、真实状态码与网关侧耗时，伪造不了。

需要凭证：本脚本调用 `tcb logs search`，**必须有该环境的登录态**（评委没有，所以只随包交结果 JSON）。
结果 JSON 里同时记下每条 CLS 检索语句，任何有账号的人都能原样复算。

运行：.\\.venv\\Scripts\\python.exe scripts/fetch_gateway_evidence.py --env <EnvId> --hours 2
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent

QUERIES = [
    ("状态码分布", 'logType:accesslog | select statusCode, count(*) as n group by statusCode order by n desc limit 20'),
    ("客户端分布", 'logType:accesslog | select userAgent, count(*) as n group by userAgent order by n desc limit 10'),
    ("网关侧耗时", 'logType:accesslog | select count(*) as n, max(cast(timeCost as bigint)) as max_ms, round(avg(cast(timeCost as double)),1) as avg_ms'),
    ("独立出口IP数", 'logType:accesslog | select count(*) as n, count(distinct sourceIp) as ips'),
    ("按路径分布", 'logType:accesslog | select path, count(*) as n group by path order by n desc limit 15'),
    ("非2xx明细", 'logType:accesslog and not statusCode:200 | select statusCode, path, count(*) as n group by statusCode, path order by n desc limit 20'),
]


def run(env, q, hours):
    import tcb_cli
    p = tcb_cli.run(["logs", "search", "-e", env, "-q", q, "-t", f"{hours}h", "-l", "20", "--json"])
    try:
        d = tcb_cli.json_out(p)
    except tcb_cli.CliError as e:
        return {"error": str(e)}
    if "error" in d:
        return {"error": d["error"]}
    lr = d.get("data", {}).get("LogResults", {})
    recs = [json.loads(x) if isinstance(x, str) else x for x in (lr.get("AnalysisRecords") or [])]
    return {"records": recs, "window": [d.get("meta", {}).get("startTime"), d.get("meta", {}).get("endTime")]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True)
    ap.add_argument("--hours", type=int, default=2)
    ap.add_argument("--out", default=str(ROOT / "docs" / "证据" / "公网网关流量证据.json"))
    a = ap.parse_args()

    out = {"env_id": a.env, "hours": a.hours, "source": "CloudBase 网关访问日志（CLS logType:accesslog）",
           "note": "平台侧真实到达流量记录，非自测脚本构造；复算需该环境登录态。", "queries": []}
    for name, q in QUERIES:
        r = run(a.env, q, a.hours)
        out["queries"].append({"name": name, "cls_query": q, **r})
        print(f"— {name}: {json.dumps(r.get('records', r), ensure_ascii=False)[:260]}")

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("证据已写入", a.out)


if __name__ == "__main__":
    main()
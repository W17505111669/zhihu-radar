"""一眼看清云托管**真实运行状态**：实际实例数 / 规格配置 / 点数用量。

为什么必须单独有它：
  `MinNum/MaxNum` 只是**期望配置**，`DescribeCloudRunServerDetail` 与 `DescribeVersionDetail`
  都没有实时副本数字段 —— **读配置永远判不出是否真缩容到 0**。
  唯一能读到实际实例数的是 `tcbr / DescribeCloudRunPodList`（2022-02-17）。
  判断冷启动看 `PodId` / `CreateTime` 有没有换，比看响应时间可靠得多
  （响应快也可能是别人刚访问过，见 docs/CloudBase上线执行清单.md 里那次作废的测量）。

运行：.\\.venv\\Scripts\\python.exe scripts/cloudrun_status.py --env <EnvId> [--service radar]
"""
import argparse
import json
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def tcb(args, body=None, ver=None):
    cmd = ["tcb"] + args
    if body is not None:
        cmd += ["--api-version", ver, "--body", json.dumps(body, ensure_ascii=False)]
    cmd += ["--json"]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore", shell=True)
    raw = p.stdout or ""
    i = raw.find("{")
    if i < 0:
        return {"error": (raw + (p.stderr or ""))[:200]}
    return json.JSONDecoder().raw_decode(raw[i:])[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True)
    ap.add_argument("--service", default="radar")
    a = ap.parse_args()

    pods = tcb(["api", "tcbr", "DescribeCloudRunPodList", "-e", a.env],
               {"EnvId": a.env, "ServerName": a.service, "PageSize": 50, "PageNum": 1}, "2022-02-17")
    pd = pods.get("data", {})
    print(f"实际运行实例数 TotalCount = {pd.get('TotalCount')}")
    for p in pd.get("PodList", []):
        print(f"  PodId={p.get('PodId')}  Status={p.get('Status')}  CreateTime={p.get('CreateTime')}")
    if pd.get("TotalCount") == 0:
        print("  → 已缩容到零，下一次域名访问会触发冷启动（官方提示可能约 30 秒）")

    det = tcb(["cloudrun", "detail", "-e", a.env, "-s", a.service])
    cfg = det.get("data", det).get("ServerConfig", {})
    print("期望配置:", {k: cfg.get(k) for k in ("Cpu", "Mem", "MinNum", "MaxNum", "OperationMode", "TimerScale")})
    print("线上版本:", [v.get("VersionName") for v in det.get("data", det).get("OnlineVersionInfos", [])])

    print("\n点数用量（账单口径；官方统计延迟不超过 2 天，刚跑完的用量可能还显示 0）：")
    p = subprocess.run(["tcb", "env", "usage", "-e", a.env], capture_output=True, text=True,
                       encoding="utf-8", errors="ignore", shell=True)
    for ln in (p.stdout or "").splitlines():
        if "│" in ln or "┌" in ln or "├" in ln:      # 表格边框行不要，只要结论行
            continue
        if any(k in ln for k in ("billing cycle", "resource points", "Resource pack usage", "Pay-as-you-go")):
            print("  " + ln.strip())


if __name__ == "__main__":
    main()
"""把仓库 backend/.env 的**白名单键**合并进云托管线上 EnvParams（只增改指定键，其余原样保留）。

为什么单独一个脚本：
  · `deploy_cloudrun.py` 刻意**不传** --env-params（官方 --help：传了就是全量覆盖，
    传坏即抹掉 JWT_SECRET）。发布与环境变量是两件事，必须分开。
  · `set_cloudrun_spec.py` 明确**禁止**触碰 EnvParams（读回不一致就报错）。

安全口径（与项目既有硬约束一致）：
  · 只读 backend/.env 的白名单键，**绝不打印任何值**，日志只出现键名与 sha256 前 8 位。
  · 合并而非覆盖：线上已有的 JWT_SECRET / ENV / PORT / FORWARDED_ALLOW_IPS 一律保留。
  · 提交后**必须读回逐值核验**；接口返回 RequestId ≠ 配置真的落库。

运行：.\\.venv\\Scripts\\python.exe scripts/set_cloudrun_env.py --env <EnvId> --service radar \
        --keys LLM_API_KEY,LLM_BASE_URL,LLM_MODEL,ZHIHU_ACCESS_SECRET
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tcb_cli  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
API_VER = "2022-02-17"
ALLOW = ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "ZHIHU_ACCESS_SECRET",
         "ZHIHU_APP_ID", "ZHIHU_APP_KEY", "ZHIHU_OAUTH_REDIRECT_URI")
KEEP = [
    "ServerName", "OpenAccessTypes", "Cpu", "Mem", "MinNum", "MaxNum",
    "PolicyDetails", "CustomLogs", "EnvParams", "InitialDelaySeconds",
    "Port", "HasDockerfile", "Dockerfile", "BuildDir", "InternalAccess",
    "TimerScale", "OperationMode", "EntryPoint", "Cmd", "SessionAffinity",
]


def fp(v: str) -> str:
    """值的指纹：只用于比对，绝不泄露原值。"""
    return hashlib.sha256(str(v).encode("utf-8")).hexdigest()[:8]


def tcb(args, body=None):
    if body is not None:
        args = args + ["--api-version", API_VER, "--body", json.dumps(body, ensure_ascii=False)]
    return tcb_cli.json_out(tcb_cli.run(args + ["--json"]))


def read_cfg(env, svc):
    cfg = tcb(["cloudrun", "detail", "-e", env, "-s", svc]).get("data", {}).get("ServerConfig")
    if not cfg:
        raise SystemExit("✗ 读不到 ServerConfig，拒绝继续（读回失败不等于配置为空）")
    return cfg


def parse_env(raw):
    if not raw:
        return {}
    d = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if not isinstance(d, dict):
        raise SystemExit("✗ EnvParams 不是键值对象，拒绝继续")
    return {str(k): str(v) for k, v in d.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True)
    ap.add_argument("--service", default="radar")
    ap.add_argument("--keys", default="LLM_API_KEY,LLM_BASE_URL,LLM_MODEL,ZHIHU_ACCESS_SECRET")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    want = [k.strip() for k in a.keys.split(",") if k.strip()]
    bad = [k for k in want if k not in ALLOW]
    if bad:
        raise SystemExit(f"✗ 不在白名单内的键：{bad}；本脚本只允许 {ALLOW}")

    from dotenv import dotenv_values
    src = dotenv_values(ROOT / "backend" / ".env")
    add = {k: str(src[k]) for k in want if src.get(k)}
    missing = [k for k in want if k not in add]
    if missing:
        raise SystemExit(f"✗ backend/.env 里没有这些键或值为空：{missing}")

    cfg = read_cfg(a.env, a.service)
    cur = parse_env(cfg.get("EnvParams"))
    # 【实测坑，2026-12-06 当场踩到】UpdateCloudRunServerConfig **会静默丢弃**
    # ServerBaseConfig 里的 TimerScale / OperationMode（官方 ServerConfig 已废弃）。
    # 本脚本只想改环境变量，却把 07:30–20:00 的保活定时清成了 []，评委又会撞冷启动。
    # 所以：先记下这两项，提交后读回，漂了就用 SubmitServerConfigChangeDiff 补回去。
    keep_mode = cfg.get("OperationMode")
    keep_timer = cfg.get("TimerScale")
    merged = dict(cur)
    merged.update(add)

    print("线上已有键（值不打印）:", sorted(cur))
    print("本次写入键:", sorted(add))
    print("指纹（sha256 前 8 位）:", {k: fp(v) for k, v in add.items()})
    unchanged = [k for k in cur if k not in add]
    print("原样保留键:", sorted(unchanged))
    if a.dry_run:
        print("(dry-run，未提交)")
        return

    base = {k: cfg[k] for k in KEEP if k in cfg and cfg[k] not in (None, "")}
    base["EnvId"] = a.env
    base["ServerName"] = a.service
    base["EnvParams"] = json.dumps(merged, ensure_ascii=False)
    r = tcb(["api", "tcbr", "UpdateCloudRunServerConfig", "-e", a.env],
            {"EnvId": a.env, "ServerBaseConfig": base})
    if "error" in r:
        raise SystemExit("失败：" + json.dumps(r["error"], ensure_ascii=False))
    print("✓ 已提交，RequestId =", r.get("data", {}).get("RequestId"))

    back_cfg = read_cfg(a.env, a.service)
    back = parse_env(back_cfg.get("EnvParams"))
    drift = [k for k, v in merged.items() if back.get(k) != v]
    lost = [k for k in cur if k not in back]
    if drift or lost:
        raise SystemExit(f"✗ 读回不一致（键名，值不打印）：漂移={drift} 丢失={lost}；请立刻核对线上密钥")
    print("✓ 读回逐值一致：", len(back), "个键；新增/更新", len(add), "个，原有", len(unchanged), "个全部保留")

    # 保活定时/运行模式被规格接口丢弃时补回去（Items 是唯一能落库这两项的路径）。
    items = []
    if keep_mode and back_cfg.get("OperationMode") != keep_mode:
        items.append({"Key": "OperationMode", "Value": keep_mode})
    if keep_timer and back_cfg.get("TimerScale") != keep_timer:
        items.append({"Key": "TimerScale", "TimerScale": keep_timer})
    if not items:
        print("✓ 运行模式与保活定时未受影响")
        return
    print("⚠ 规格接口丢弃了运行模式/保活定时，正在用 SubmitServerConfigChangeDiff 补回:",
          [i["Key"] for i in items])
    for attempt in range(10):
        r2 = tcb(["api", "tcbr", "SubmitServerConfigChangeDiff", "-e", a.env],
                 {"EnvId": a.env, "ServerName": a.service, "Items": items})
        err = r2.get("error") or {}
        if not err:
            break
        if err.get("code") != "ResourceInUse":
            raise SystemExit("✗ 保活定时补回失败：" + json.dumps(err, ensure_ascii=False))
        print(f"… 平台有发布任务在跑，20s 后重试 {attempt + 1}/10")
        time.sleep(20)
    else:
        raise SystemExit("✗ 等不到发布任务结束，保活定时未补回；请手动跑 set_cloudrun_spec.py")
    final = read_cfg(a.env, a.service)
    if keep_timer and final.get("TimerScale") != keep_timer:
        raise SystemExit("✗ 保活定时补回后读回仍不一致，请手动核对")
    print("✓ 运行模式与保活定时已补回并读回一致")


if __name__ == "__main__":
    main()
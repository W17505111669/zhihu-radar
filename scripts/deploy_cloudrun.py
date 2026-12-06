"""一条命令完成「干净暂存 → 云托管发布 → 读回核验」，密钥全程只透传不打印。

为什么要有这个脚本：手工敲 `tcb cloudrun deploy` 有四个必踩的坑
  ① `--source` 指仓库根会把 `backend/.env` 明文上传（CLI 打包不读 .dockerignore）；
  ② `--env-params` 一旦传了就是**全量覆盖**线上环境变量，传坏即抹掉 JWT_SECRET，
     ENV=production 下应用直接拒绝启动。**官方 --help 逐字：omit to keep them** ——
     所以本脚本**根本不传这个参数**，让平台保留线上值，既不会抹掉也没有注入面；
  ③ 非 TTY 下「Enable gray deployment?」交互提示会静默吞掉整次部署，退出码仍是 0；
  ④ 发布完只看「命令成功」，不核验版本号/环境变量/扩缩容配置是否真的对了。

对抗审查修掉的两条（2026-12-06）：
  - 读回失败曾被当成发布成功：`_json_out` 解析不出 JSON 时返回 raw 兜底，
    `.get("data", {})` 得 {}，于是 `new_ver == old_ver` 为假、检查反而通过。现在读不到就响亮失败。
  - 按关键词 "JWT_SECRET" 过滤日志挡不住 cmd 报错里的**密钥片段**。现在改为
    **按真实密钥值做字面量脱敏**，并且 CLI 调用不经 cmd.exe（见 scripts/tcb_cli.py）。

运行：.\\.venv\\Scripts\\python.exe scripts/deploy_cloudrun.py --env <EnvId> [--service radar]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tcb_cli  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
SCALE_KEYS = ("Cpu", "Mem", "MinNum", "MaxNum", "OperationMode", "TimerScale")


def detail(env, svc):
    """读线上配置。读不到就抛，**绝不返回 {} 让调用方误以为读回成功**。"""
    d = tcb_cli.json_out(tcb_cli.run(["cloudrun", "detail", "-e", env, "-s", svc, "--json"]))
    data = d.get("data") or {}
    if not data.get("ServerConfig") or not data.get("OnlineVersionInfos"):
        raise SystemExit("✗ 读不到线上版本/配置，拒绝据此判定发布结果")
    return data


def env_map(sc):
    raw = sc.get("EnvParams") or ""
    if isinstance(raw, str) and raw.lstrip().startswith("{"):
        return json.loads(raw)
    if isinstance(raw, dict):
        return raw
    out = {}
    for it in (raw if isinstance(raw, list) else str(raw).splitlines()):
        if isinstance(it, dict):
            out[it.get("Key", "")] = it.get("Value", "")
        elif isinstance(it, str) and "=" in it:
            k, v = it.split("=", 1)
            out[k] = v
    return out


def redact(text, secrets):
    """按**真实值**脱敏，而不是按关键词猜。空值跳过，免得把整篇日志替换掉。"""
    for s in secrets:
        if s and len(s) >= 8:
            text = text.replace(s, "***REDACTED***")
    return text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True)
    ap.add_argument("--service", default="radar")
    ap.add_argument("--skip-build", action="store_true")
    a = ap.parse_args()

    before = detail(a.env, a.service)
    old_ver = [v.get("VersionName") for v in before["OnlineVersionInfos"]]
    sc = before["ServerConfig"]
    env_before = env_map(sc)
    if not env_before.get("JWT_SECRET"):
        raise SystemExit("线上读不到 JWT_SECRET，拒绝发布（先确认线上环境变量正常）")
    secrets = [v for v in env_before.values() if isinstance(v, str)]
    print("发布前在线版本:", old_ver, "| EnvParams 键（值不打印）:", sorted(env_before))
    print("发布前扩缩容:", {k: sc.get(k) for k in SCALE_KEYS})

    if not a.skip_build:
        import subprocess
        r = subprocess.run([sys.executable, str(ROOT / "scripts/build_deploy_staging.py")],
                           cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="ignore")
        print(redact((r.stdout or "").strip()[-600:], secrets))
        if r.returncode != 0:
            raise SystemExit("暂存目录构建失败，已中止：" + redact((r.stderr or "")[-400:], secrets))

    # 上传前对**最终目录**再验一次干净：--skip-build 时目录可能是上次预览留下的，
    # 本地 _serve_staging 会 import 它并写下 __pycache__/*.pyc；
    # CLI 的 codeToZip 只忽略 logs/.git/node_modules，会把 .pyc 一并上传。
    stage = ROOT / "deploy_staging"
    dirty = [p.relative_to(stage).as_posix() for p in stage.rglob("*")
             if p.is_file() and ("__pycache__" in p.parts or p.suffix in (".pyc", ".pyo", ".db")
                                 or p.name == ".env")]
    if dirty:
        raise SystemExit("暂存目录不干净，拒绝发布（先重跑 scripts/build_deploy_staging.py）：\n  "
                         + "\n  ".join(dirty[:20]))

    # **不传 --env-params**：官方 --help 明确「omit to keep them」，传了就是全量覆盖。
    cmd = ["cloudrun", "deploy", "-e", a.env, "-s", a.service,
           "--source", "deploy_staging", "--port", "8000",
           "--min-num", "0", "--max-num", "1", "--open-access-types", "PUBLIC",
           "--force", "--wait"]
    p = tcb_cli.run(cmd, stdin="\n", cwd=str(ROOT), extra_env={"CI": "true"}, timeout=1800)
    print(redact(((p.stdout or "") + (p.stderr or ""))[-1500:], secrets))
    if p.returncode != 0:
        raise SystemExit(f"发布命令退出码 {p.returncode}")

    after = detail(a.env, a.service)
    new_ver = [v.get("VersionName") for v in after["OnlineVersionInfos"]]
    sc2 = after["ServerConfig"]
    print("发布后在线版本:", new_ver)
    print("发布后扩缩容:", {k: sc2.get(k) for k in SCALE_KEYS})
    if not new_ver or new_ver == old_ver:
        raise SystemExit("✗ 在线版本号没变，发布没有真正生效")
    env_after = env_map(sc2)
    if env_after != env_before:
        raise SystemExit("✗ 线上 EnvParams 变了（键：" + ",".join(sorted(set(env_after) ^ set(env_before)))
                         + "）；本脚本不传 --env-params，任何变化都说明出了意外，请立刻核对密钥")
    for k in SCALE_KEYS:
        if sc2.get(k) != sc.get(k):
            print(f"⚠ 发布把 {k} 改了：{sc.get(k)!r} → {sc2.get(k)!r}（用 set_cloudrun_spec.py 复原）")
    print("✓ 发布完成：版本号已递增、EnvParams 逐值一致、扩缩容配置已读回")


if __name__ == "__main__":
    main()
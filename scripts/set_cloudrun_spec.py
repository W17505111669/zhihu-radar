"""调整 CloudBase 云托管服务规格 / 最小最大实例数 / 运行模式 / 定时扩缩容。

为什么需要它：`tcb cloudrun deploy` 只有 --port/--min-num/--max-num，**没有 --cpu/--mem**，
默认建出来是 1 核 2 GiB = 119 点/小时，是 0.5 核 1 GiB 的两倍烧法。
免费体验环境每月 3000 点，规格直接决定 Demo 能撑几天。

接口：tcbr / 2022-02-17。**两个接口各管一段，不能混用（2026-12-06 实测）**：
  - `UpdateCloudRunServerConfig` + `ServerBaseConfig`：Cpu / Mem / MinNum / MaxNum / InitialDelaySeconds 生效。
  - `SubmitServerConfigChangeDiff` + `Items`（DiffConfigItem 数组）：OperationMode / TimerScale 生效。
  把 OperationMode / TimerScale 塞进 ServerBaseConfig 会**返回 RequestId 但静默丢弃**，
  读回仍是 alwaysScale / []。官方 UpdateCloudRunServer 文档已把 ServerConfig 标为「已废弃」，这就是原因。

三条来自实测的硬规矩，都已固化在下面：
  ① 规格没变就**不调**规格接口——它会滚出新版本，随后的 diff 提交会撞 ResourceInUse 锁；
     真需要两段都改时，diff 提交带**有界重试**等发布任务结束。
  ② 定时校验看的是**生效后的模式**（新旗标优先，否则线上旧值），不是「新旧任一为 custom」。
  ③ 写完**强制读回核验**，读不到就响亮失败，绝不把「读回失败」当成「读回为空但成功」。

运行：
  .\\.venv\\Scripts\\python.exe scripts/set_cloudrun_spec.py --env <EnvId> --service radar --cpu 0.5 --mem 1
  .\\.venv\\Scripts\\python.exe scripts/set_cloudrun_spec.py --env <EnvId> --service radar --min-num 0
  # 评审窗口保活（平台原生定时扩缩容，不是应用内自请求）：
  .\\.venv\\Scripts\\python.exe scripts/set_cloudrun_spec.py --env <EnvId> --service radar \
      --operation-mode custom --timer-json "[{\\"CycleType\\":\\"day\\",\\"StartDate\\":\\"2026-12-07\\",...}]"

安全：EnvParams 内含 JWT_SECRET，脚本**只透传不打印**；CLI 调用走 scripts/tcb_cli.py（不经 cmd.exe）。
"""
import argparse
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

API_VER = "2022-02-17"
# 只回写这些字段；其余（ImageUrl/版本号等）由平台自己维护，回写反而报错。
KEEP = [
    "ServerName", "OpenAccessTypes", "Cpu", "Mem", "MinNum", "MaxNum",
    "PolicyDetails", "CustomLogs", "EnvParams", "InitialDelaySeconds",
    "Port", "HasDockerfile", "Dockerfile", "BuildDir", "InternalAccess",
    "TimerScale", "OperationMode", "EntryPoint", "Cmd", "SessionAffinity",
]
SPEC_KEYS = ("Cpu", "Mem", "MinNum", "MaxNum", "InitialDelaySeconds")


def tcb(args, body=None):
    if body is not None:
        args = args + ["--api-version", API_VER, "--body", json.dumps(body, ensure_ascii=False)]
    p = tcb_cli.run(args + ["--json"])
    return tcb_cli.json_out(p)


def _secs(hhmmss):
    """'07:30:00' → 27000。缺值当 0，格式坏了直接拒绝，别拿脏值去比较。"""
    parts = str(hhmmss or "0:0:0").split(":")
    if len(parts) != 3:
        raise SystemExit(f"StartTime/EndTime 必须是 HH:MM:SS：{hhmmss!r}")
    h, m, s = (int(x) for x in parts)
    return h * 3600 + m * 60 + s


def read_cfg(env, svc):
    cfg = tcb(["cloudrun", "detail", "-e", env, "-s", svc]).get("data", {}).get("ServerConfig")
    if not cfg:
        raise SystemExit("✗ 读不到 ServerConfig，拒绝继续（读回失败不等于配置为空）")
    return cfg


def submit_diff(env, svc, items, tries=10, gap=20):
    """规格变更会滚版本，发布任务运行中提交配置会被 ResourceInUse 拒。有界重试等它结束。"""
    for i in range(tries):
        r = tcb(["api", "tcbr", "SubmitServerConfigChangeDiff", "-e", env],
                {"EnvId": env, "ServerName": svc, "Items": items})
        err = r.get("error") or {}
        if not err:
            return r
        if err.get("code") != "ResourceInUse":
            raise SystemExit("定时/模式提交失败：" + json.dumps(err, ensure_ascii=False))
        print(f"… 平台有发布任务在跑（ResourceInUse），{gap}s 后重试 {i + 1}/{tries}")
        time.sleep(gap)
    raise SystemExit("✗ 等不到发布任务结束，定时/模式未提交；规格可能已改，请重跑本命令补齐")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True)
    ap.add_argument("--service", default="radar")
    ap.add_argument("--cpu", type=float)
    ap.add_argument("--mem", type=float)
    ap.add_argument("--min-num", type=int)
    ap.add_argument("--max-num", type=int)
    ap.add_argument("--initial-delay", type=int)
    ap.add_argument("--operation-mode", choices=["noScale", "condScale", "alwaysScale", "custom", "manualScale"])
    ap.add_argument("--timer-json", help='TimerScale 数组 JSON，如 [{"CycleType":"day",...}]；传 [] 清空')
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    cfg = read_cfg(a.env, a.service)
    before = {k: cfg.get(k) for k in SPEC_KEYS + ("OperationMode", "TimerScale")}

    base = {k: cfg[k] for k in KEEP if k in cfg and cfg[k] not in (None, "")}
    base["EnvId"] = a.env
    base["ServerName"] = a.service
    for flag, key in ((a.cpu, "Cpu"), (a.mem, "Mem"), (a.min_num, "MinNum"),
                      (a.max_num, "MaxNum"), (a.initial_delay, "InitialDelaySeconds")):
        if flag is not None:
            base[key] = flag

    # 内存必须是 CPU 的 2 倍（官方约束），不满足直接拒绝，别让平台报半截错。
    if abs(base.get("Mem", 0) - 2 * base.get("Cpu", 0)) > 1e-9:
        raise SystemExit(f"内存必须是 CPU 的 2 倍：Cpu={base.get('Cpu')} Mem={base.get('Mem')}")
    # 单实例是本作的硬约束：SQLite 落在容器临时盘，多实例 = 多份互不相通的库，
    # 评委的沙盒会「刚建好就消失」。要横向扩容必须先换成共享数据库。
    if base.get("MaxNum", 1) > 1:
        raise SystemExit("MaxNum>1 会让 SQLite 临时盘分裂成多份库，本作禁止；先换共享数据库再说。")

    timer = json.loads(a.timer_json) if a.timer_json is not None else None
    # 判据是**生效后的模式**：新旗标优先，没给才看线上旧值。
    # 写成「新旗标不是 custom 且 旧值也不是 custom」会放行「切离 custom 的同时提交定时」的矛盾组合。
    effective_mode = a.operation_mode or cfg.get("OperationMode")
    if timer:
        if effective_mode != "custom":
            raise SystemExit("定时扩缩容只在自定义模式生效（官方：运行模式=自定义）。请加 --operation-mode custom")
        if any(int(t.get("ReplicaNum", 0)) <= base.get("MinNum", 0) for t in timer):
            raise SystemExit("官方约束：定时扩容的实例数需**大于**自动扩缩容的最小实例数（MinNum）")
        if any(int(t.get("ReplicaNum", 0)) > base.get("MaxNum", 1) for t in timer):
            raise SystemExit("定时副本数不得超过 MaxNum（本作 MaxNum=1，SQLite 临时盘禁止多实例）")
        # 平台实测约束（2026-12-06）：多条定时的**时段**不得重叠，**跨日期也算重叠**
        # （三条不同日期、时段相交的配置被 InvalidParameter「定时扩缩容配置时间重叠」拒绝）。
        # 连续多天同一时段要写成**一条**：StartDate→EndDate 日期区间 + 单个 StartTime/EndTime。
        spans = sorted((_secs(t.get("StartTime")), _secs(t.get("EndTime"))) for t in timer)
        for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
            if s2 < e1:
                raise SystemExit("平台拒绝时段重叠的定时配置（跨日期也算重叠）；"
                                 "连续多天同一时段请合并成一条：StartDate→EndDate + 单个 StartTime/EndTime")

    after = {k: base.get(k) for k in SPEC_KEYS}
    after["OperationMode"] = effective_mode
    after["TimerScale"] = timer if timer is not None else cfg.get("TimerScale")
    spec_changed = {k for k in SPEC_KEYS if base.get(k) != cfg.get(k)}
    print("改前:", before)
    print("改后:", after)
    print("规格实际变更:", sorted(spec_changed) or "无（跳过规格接口，避免无谓滚版本）")
    if a.dry_run:
        print("(dry-run，未提交)")
        return

    # ① 规格/副本数/就绪延迟：**只有真的变了才调**。无谓调用会滚新版本并锁住后面的 diff 提交。
    if spec_changed:
        r = tcb(["api", "tcbr", "UpdateCloudRunServerConfig", "-e", a.env],
                {"EnvId": a.env, "ServerBaseConfig": base})
        if "error" in r:
            raise SystemExit("失败：" + json.dumps(r["error"], ensure_ascii=False))
        print("✓ 规格已提交，RequestId =", r.get("data", {}).get("RequestId"))

    # ② 运行模式 / 定时扩缩容：**必须**走 SubmitServerConfigChangeDiff 的 Items（DiffConfigItem）。
    items = []
    if a.operation_mode and a.operation_mode != cfg.get("OperationMode"):
        items.append({"Key": "OperationMode", "Value": a.operation_mode})
    if timer is not None and timer != cfg.get("TimerScale"):
        items.append({"Key": "TimerScale", "TimerScale": timer})
    if items:
        r2 = submit_diff(a.env, a.service, items)
        print("✓ 模式/定时已提交，TaskId =", r2.get("data", {}).get("TaskId"))

    # ③ 读回核验：接口返回 RequestId ≠ 配置真的落库。不核验就等于没改。
    back = read_cfg(a.env, a.service)
    drift = {k: (v, back.get(k)) for k, v in after.items() if back.get(k) != v}
    if drift:
        raise SystemExit("✗ 读回不一致（期望, 实际）：" + json.dumps(drift, ensure_ascii=False))
    if back.get("EnvParams") != cfg.get("EnvParams"):
        raise SystemExit("✗ EnvParams 被改动了（值不打印）；本命令不应触碰环境变量，请立刻核对线上密钥")
    print("✓ 读回一致，配置已真正生效")


if __name__ == "__main__":
    main()
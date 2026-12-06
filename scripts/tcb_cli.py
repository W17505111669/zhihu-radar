"""统一调用 CloudBase CLI：**绕开 cmd.exe**，避免 JSON 入参被二次解析。

为什么必须绕（2026-12-06 对抗审查坐实，不是假想）：
  Windows 上 `tcb` 是 npm 的 .cmd 批处理 shim，`subprocess(..., shell=True)` 会经 cmd.exe。
  Python 的 list2cmdline 把 JSON 里的引号转义成 `\\"`，而 **cmd.exe 不认 `\\"`**，
  它只按 `"` 翻转引号状态。于是一串 JSON 会把引号奇偶翻乱，后果有二：
    ① 值里含 `%VAR%` → cmd 无条件展开，**密钥被静默改写**后照样上线，退出码还是 0；
    ② 值里含空格 + `&` → 命令在 `&` 处被截断，密钥剩余片段被当作命令名执行，
       cmd 的报错行不含 "JWT_SECRET" 字面量，会绕过按关键词过滤的日志脱敏被打印出来。
  直接用 `node <cli 入口>` + shell=False，整条链路只有 CreateProcess 与 node 的 argv 解析，
  没有 cmd.exe，就没有展开也没有截断。

只负责「怎么调」，不负责打印：调用方自己决定输出什么，密钥一律不打印。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


class CliError(RuntimeError):
    pass


def _entry() -> list[str]:
    """解析出 [node.exe, <@cloudbase/cli/bin/tcb>]。找不到就响亮失败，不回落 shell。"""
    node = shutil.which("node")
    if not node:
        raise CliError("PATH 里找不到 node，无法调用 CloudBase CLI")
    shim = shutil.which("tcb") or shutil.which("tcb.cmd")
    if not shim:
        raise CliError("PATH 里找不到 tcb，先安装 @cloudbase/cli")
    p = Path(shim)
    # npm 全局 shim 与 node_modules 同级；也兼容直接指向 bin/tcb 的情形
    cands = [p.parent / "node_modules/@cloudbase/cli/bin/tcb", p]
    for c in cands:
        if c.is_file():
            return [node, str(c)]
    raise CliError(f"解析不到 CLI 入口，候选都不存在：{[str(c) for c in cands]}")


def run(args: list[str], *, stdin: str | None = None, cwd: str | None = None,
        extra_env: dict | None = None, timeout: int = 900) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    if extra_env:
        e.update(extra_env)
    return subprocess.run(_entry() + args, input=stdin, capture_output=True, text=True,
                          encoding="utf-8", errors="ignore", shell=False, cwd=cwd,
                          env=e, timeout=timeout)


def json_out(p: subprocess.CompletedProcess) -> dict:
    """只认 stdout/stderr 里的第一个 JSON 对象；解析不出来就报错，**不返回半截 raw**。

    返回 raw 兜底是上一版的坑：调用方 .get("data", {}) 拿到 {}，
    于是「读回失败」被当成「读回成功但字段为空」，核验整个失效。
    """
    for raw in ((p.stdout or ""), (p.stderr or "")):
        i = raw.find("{")
        if i < 0:
            continue
        try:
            return json.JSONDecoder().raw_decode(raw[i:])[0]
        except ValueError:
            continue
    raise CliError(f"CLI 没有返回可解析 JSON（退出码 {p.returncode}）")
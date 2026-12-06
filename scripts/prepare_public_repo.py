"""公开仓库发布准备：算出**确切要公开的文件集**并做发布前凭据扫描。

为什么不用 `git add .`：git 候选集里有旧语料备份、被 v11 取代的旧装配器、
模块级硬读 backend/.env 的采集脚本、内部 AI 交接稿、以及描述另一个产品的契约文档。
以提交包白名单为基准，再按发布前审计补漏删冗。

审计发现的三处硬伤（本脚本的 ADD/REMOVE 就是为它们）：
  1. tests/test_v21_ui_completeness.py 会 read_text("scripts/_serve_staging.py")，
     该脚本不在白名单 → 公开仓里 pytest 直接 FileNotFoundError。
  2. 白名单是手写枚举，新增的 tests/test_v22_authenticity_rubric.py 掉队 → 静默丢 10 项闸门。
     所以 tests 段改成 glob 全收 test_*.py，并排除 *_test.py（forge/guoren 会 import 被排除的旧模块）。
  3. 缺 LICENSE → 公开仓默认「保留所有权利」，开源加分项反而扣分。

用法：python scripts/prepare_public_repo.py
输出：data/public_fileset.txt（逐行文件路径）+ 扫描结论。退出码 0 才允许提交。
"""
from __future__ import annotations

import ast
import pathlib
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")
ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "public_fileset.txt"

# 审计后补进来的（缺了会让公开仓跑不起来或扣分）
ADD = [
    "LICENSE",
    ".gitattributes",                     # 保证 run.sh 以 LF 存储，Linux 评委才跑得起来
    "scripts/_serve_staging.py",          # test_v21 硬读它
    "scripts/rejudge_authenticity.py",    # authenticity.py / real_corpus.py 注释点名
    "scripts/validate_real_corpus.py",    # 开发日志点名，评委可复算
    # V24 换源后 seed_corpus.REAL_HOT_PATH 硬读它；缺了 serve_hot_topics 会静默回退虚构话题，
    # 公开仓与提交包都会「代码在、数据不在」。build_package.py:24 现已收录，这里保留做双保险。
    "backend/saas/real_hot.json",
    # 提交前事实核查（2026-12-06 18:2x）查出的两处「文档引用了、交付物里没有」：
    # README:409 / 数据真实性说明:276 / 提交说明:804 都把这份 74 条硬耦合审计当留证引用，
    # 提交说明:208 把热榜装配器列为可复算管线的一环。评委按路径去翻会扑空 → 留证等于不存在。
    "docs/审计_演示转真实语料耦合清单.md",
    "scripts/assemble_real_hot.py",
]
# 审计后剔除的（docs/公网上线手册.md 原有本机网络/主目录指纹，已就地脱敏，故保留：
# 它是有价值的部署工程记录，且 scripts/build_package.py 的 INCLUDE 点名了它，排除会留死指针）
REMOVE: set[str] = set()
# pytest 默认会收集 *_test.py，而 forge/guoren 依赖被排除的旧模块 → collection 阶段就崩
DROP_PATTERNS = [re.compile(r"^tests/.*_test\.py$"), re.compile(r".*\.bak\d*$")]


def whitelist() -> list[str]:
    tree = ast.parse((ROOT / "scripts" / "build_package.py").read_text(encoding="utf-8"))
    inc, globs = [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "INCLUDE":
                    inc = ast.literal_eval(node.value)
                elif isinstance(t, ast.Name) and t.id == "GLOBS":
                    globs = ast.literal_eval(node.value)
    files = list(inc)
    for g in globs:
        files += [p.relative_to(ROOT).as_posix() for p in ROOT.glob(g) if p.is_file()]
    return files


def main() -> int:
    files = set(whitelist()) | set(ADD)
    # tests 段全收，避免手写枚举漏掉新增闸门
    files |= {p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").glob("test_*.py")}
    files -= REMOVE
    files = {f for f in files if not any(rx.match(f) for rx in DROP_PATTERNS)}
    files = {f for f in files if "__pycache__" not in f and not f.endswith(".env")}

    missing = sorted(f for f in files if not (ROOT / f).is_file())
    ordered = sorted(files)
    OUT.write_text("\n".join(ordered) + "\n", encoding="utf-8")
    print(f"公开文件集 {len(ordered)} 个 → {OUT.name}")
    if missing:
        print("✗ 以下文件在清单里但磁盘上不存在：")
        for m in missing:
            print("   " + m)

    # ── 发布前凭据扫描：只报命中与否与位置，绝不打印值 ──
    env = ROOT / "backend" / ".env"
    secrets: dict[str, str] = {}
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
            if m and len(m.group(2).strip()) >= 8:
                secrets[m.group(1)] = m.group(2).strip()
    pats = {
        "sk- 形态": re.compile(r"sk-[A-Za-z0-9]{20,}"),
        "PEM 私钥": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        "GitHub token": re.compile(r"(ghp_|github_pat_)[A-Za-z0-9_]{20,}"),
        "腾讯云 SecretId": re.compile(r"AKID[A-Za-z0-9]{20,}"),
        "AWS key": re.compile(r"AKIA[A-Z0-9]{16}"),
        "JWT 三段式": re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    }
    hits, notes = [], []
    # 只有「凭据类键」命中才算硬伤。LLM_BASE_URL / LLM_MODEL / ZHIHU_API_BASE 这类
    # 是公开厂商端点与模型名，本来就该出现在 README 与 config 里，命中属预期。
    # 注意 ZHIHU_APP_ID 不含 KEY/SECRET/TOKEN/PASSWORD —— 这正是 build_package.py 安检的盲区，
    # 所以这里显式把 APP_ID 纳入敏感键。
    sens = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|APP_?ID)", re.I)
    for f in ordered:
        p = ROOT / f
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for k, v in secrets.items():
            if v in txt:
                (hits if sens.search(k) else notes).append(f"{f}: 命中 .env 键 {k}")
        for name, rx in pats.items():
            if rx.search(txt):
                hits.append(f"{f}: 命中形态 {name}")
    print(f"\n凭据扫描：{len(ordered)} 个文件 · .env 键 {len(secrets)} 个 · 形态 {len(pats)} 类")
    if notes:
        print(f"公开配置值命中 {len(notes)} 处（端点/模型名，属预期，不阻断）：")
        for h in notes[:6]:
            print("   · " + h)
        if len(notes) > 6:
            print(f"   · … 另 {len(notes)-6} 处")
    if hits:
        print("✗ 凭据命中（只报位置与键名，不报值）：")
        for h in hits:
            print("   " + h)
    else:
        print("✓ 凭据零命中")
    ok = not hits and not missing
    print("\n结论：" + ("✓ 可以提交" if ok else "✗ 先处理上面的问题"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
"""生成**干净部署暂存目录**（+ 可选 zip），供 CloudBase / 微信云托管上传。

为什么必须单独做这一步（2026-12-05 核实 @cloudbase/cli 3.9.5 源码）：
  `tcb cloudrun deploy --source <dir>` 的打包函数 codeToZip **只忽略 logs/.git/node_modules**，
  **完全不读 .dockerignore 与 .gitignore**。直接对仓库根 deploy 会：
    ① 上传实测 356 MB（.venv 79M + data 100M + backend 157M），远超必要体积；
    ② **把 backend/.env 明文上传到腾讯云**（内含真实 LLM key 与知乎 Access Secret）。
  所以部署源必须是一个只含运行必需文件的独立目录。

运行：.\\.venv\\Scripts\\python.exe scripts/build_deploy_staging.py [--zip]
产物：deploy_staging/（默认）与 舆情雷达_部署包.zip（--zip 时）
"""
import argparse
import shutil
import sys
import zipfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "deploy_staging"
ZIP = ROOT / "舆情雷达_部署包.zip"

# 运行必需文件白名单：与 Dockerfile 的 COPY 面一致，多一个都不带。
FILES = [
    "Dockerfile", ".dockerignore",
    "backend/__init__.py", "backend/llm.py", "backend/zhihu_api.py",
    "backend/requirements.txt",
    "backend/saas/seed_corpus.json", "backend/saas/real_corpus.json",
    # 随包真实热榜（hot_list 话题 + question_answers 真实回答）。漏了它线上 load_real_hot()
    # 读不到文件 → 热榜静默回退虚构 100 条，本机自测全绿而评委看到的仍是虚构热榜。
    "backend/saas/real_hot.json",
]
GLOBS = ["backend/saas/*.py", "webapp/*"]

# 绝不上传：命中即中止（不是警告）。密钥泄露不可逆。
FORBIDDEN_SUFFIX = (".env", ".db", ".db-shm", ".db-wal", ".pem", ".key")
FORBIDDEN_PARTS = ("backend/data", "deploy_staging", ".venv", ".git", "__pycache__")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", action="store_true", help="同时产出 zip")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    out = Path(args.out)

    files = [ROOT / p for p in FILES]
    for g in GLOBS:
        files.extend(sorted(ROOT.glob(g)))
    files = [f for f in files if f.is_file()]

    # 硬闸门：任何禁止项直接中止
    bad = []
    for f in files:
        rel = f.relative_to(ROOT).as_posix()
        if f.name.endswith(FORBIDDEN_SUFFIX) or any(p in rel for p in FORBIDDEN_PARTS):
            bad.append(rel)
    if bad:
        print("✗ 命中禁止上传项，已中止：", bad)
        sys.exit(1)
    # .env.example 只是变量名清单，允许；真 .env 永远不在白名单里
    assert not any(f.name == ".env" for f in files)

    if out.exists():
        shutil.rmtree(out)
    total = 0
    for f in files:
        rel = f.relative_to(ROOT)
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dst)
        total += f.stat().st_size

    # 内容级密钥扫描：文件里没有 sk- 串、没有真实凭证赋值
    import re
    key_re = re.compile(r"sk-[A-Za-z0-9]{20,}")
    leaks = []
    for f in out.rglob("*"):
        if f.is_file() and f.suffix in (".py", ".js", ".json", ".txt", ".html", ".css", ""):
            try:
                if key_re.search(f.read_text(encoding="utf-8", errors="ignore")):
                    leaks.append(str(f.relative_to(out)))
            except Exception:
                pass
    if leaks:
        print("✗ 暂存目录内检出疑似密钥，已中止：", leaks)
        sys.exit(1)

    print(f"暂存目录: {out}")
    # 本地 _serve_staging 预览会 import 这个目录，留下 __pycache__/*.pyc。
    # FORBIDDEN 硬闸门只遍历白名单 files，扫不到这些**事后生成**的产物；
    # 而 tcb cloudrun deploy --source 的 codeToZip 只忽略 logs/.git/node_modules，
    # 直接对该目录部署会把 .pyc 一并上传，--zip 分支也是 rglob 全收。
    # 所以收尾必须对最终目录再扫一遍并清除，否则「干净部署源」这句话不成立。
    purged = 0
    for d in sorted(out.rglob("__pycache__"), reverse=True):
        if d.is_dir():
            purged += sum(1 for f in d.rglob("*") if f.is_file())
            shutil.rmtree(d, ignore_errors=True)
    for f in list(out.rglob("*")):
        if f.is_file() and (f.suffix in (".pyc", ".pyo") or f.name == ".env" or f.suffix == ".db"):
            f.unlink(); purged += 1
    if purged:
        print(f"已清除预览残留: {purged} 个文件（__pycache__ / .pyc / .env / .db）")
    files = [f for f in out.rglob("*") if f.is_file()]
    total = sum(f.stat().st_size for f in files)
    print(f"文件数: {len(files)}  体积: {total / 1048576:.2f} MiB")
    print("Dockerfile 在根目录:", (out / "Dockerfile").exists())
    print("含 .env:", any(f.name == ".env" for f in out.rglob("*")))
    print("含 .db:", any(f.suffix == ".db" for f in out.rglob("*")))

    if args.zip:
        if ZIP.exists():
            ZIP.unlink()
        with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(out).as_posix())
        print(f"ZIP: {ZIP}  {ZIP.stat().st_size / 1048576:.2f} MiB")
    print("✓ 干净部署源就绪（未上传任何东西）")


if __name__ == "__main__":
    main()
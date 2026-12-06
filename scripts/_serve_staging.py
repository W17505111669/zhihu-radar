"""本地起**部署暂存目录**（deploy_staging）的服务，用于浏览器实测。

为什么不直接起仓库：仓库根带着 138 MiB 开发库，看到的不是评委看到的东西。
这里加载的字节与上传到云托管的完全一致（同一个 deploy_staging），
所以视口/渲染结论可以迁移到公网；**网络层结论仍以 scripts/verify_public.py 的公网实测为准**。

运行：.\\.venv\\Scripts\\python.exe scripts/_serve_staging.py --port 8002
"""
import argparse
import os
import pathlib
import secrets
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
STAGING = ROOT / "deploy_staging"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8002)
    ap.add_argument("--live", action="store_true",
                    help="注入仓库 backend/.env 的真实大模型/知乎密钥（默认剥离，保证零成本核验）。"
                         "库仍是独立临时库，绝不碰 backend/data/radar.db。")
    a = ap.parse_args()
    if not STAGING.is_dir():
        raise SystemExit("先跑 scripts/build_deploy_staging.py")
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="radar_staging_"))
    os.environ["ENV"] = "production"
    os.environ["JWT_SECRET"] = secrets.token_urlsafe(48)
    os.environ["DATABASE_URL"] = "sqlite:///" + (tmp / "staging.db").as_posix()
    if a.live:
        # deploy_staging 里没有 .env（打包时被排除），config.load_dotenv 找不到文件，
        # 所以这里显式把仓库 .env 的白名单键注入进程环境。**只取这四个键，不打印任何值。**
        from dotenv import dotenv_values
        src = dotenv_values(ROOT / "backend" / ".env")
        injected = []
        for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "ZHIHU_ACCESS_SECRET"):
            if src.get(k):
                os.environ[k] = str(src[k])
                injected.append(k)
        print("live 模式已注入（值不打印）：" + ", ".join(injected), flush=True)
    else:
        os.environ.pop("LLM_API_KEY", None)
        os.environ.pop("ZHIHU_ACCESS_SECRET", None)
    sys.path.insert(0, str(STAGING))
    import uvicorn
    from backend.saas.main import app
    mode = "真实密钥" if a.live else "零密钥"
    print(f"deploy_staging 服务于 http://127.0.0.1:{a.port}（独立临时库，production 模式，{mode}）", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
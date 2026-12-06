"""核验服务器：独立临时库 + 无密钥（评委视角），绝不碰 backend/data/radar.db。

端口默认 8010，避开 8000/8001/8002。库名 radar_verify_side.db，
与 pytest 的 radar_test.db **不同名**，所以可以和测试并存（但仍不要与 pytest 同时写同一库）。

`--prod` 走生产判定（ENV=production + 随机强 JWT_SECRET），
用来核验评委真正拿到的形态：沙盒 free 档、固定评委账号预置、生产计费守卫。
不给 --prod 则是开发模式，便于对照。

随提交包发布，作为「评委可自己起一个干净实例复核」的入口。
"""
import os
import pathlib
import secrets
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 库名跟端口走：多个会话各起一个核验实例时不会共用同一个库互相灌数/删数。
_port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8010
db = pathlib.Path(tempfile.gettempdir()) / f"radar_verify_side_{_port}.db"
os.environ["DATABASE_URL"] = "sqlite:///" + db.as_posix()
os.environ["LLM_API_KEY"] = ""
os.environ["ZHIHU_ACCESS_SECRET"] = ""
if "--prod" in sys.argv:
    os.environ["ENV"] = "production"
    os.environ["JWT_SECRET"] = secrets.token_urlsafe(48)
port = 8010
if "--port" in sys.argv:
    port = int(sys.argv[sys.argv.index("--port") + 1])
print(f"verify server: port={port} db={db} prod={'--prod' in sys.argv}", flush=True)
import uvicorn  # noqa: E402

uvicorn.run("backend.saas.main:app", host="127.0.0.1", port=port)
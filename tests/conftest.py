"""pytest 共享夹具：每个用例前清空限流桶，保证用例之间互不污染。

【为什么需要这个文件（真实事故，不是预防性洁癖）】
全站限流 `main._hits` 与演示入口限流 `routers._DEMO_RL` 都是**进程级、按 IP 的 60 秒滑动窗口**。
TestClient 的对端 IP 恒为 "testclient"，于是**整套用例共用同一个桶**。

test_v10_demo_rate_survives_proxy_collapse 会把 RATE_LIMIT_PER_MIN 临时调到 120 来模拟
「反代未登记 → 全场评委共用一个桶」的生产场景。这个用例在 V11 能过，纯粹是因为整轮跑 275 秒，
前面的写入早就滑出 60 秒窗口了。V12 懒加载把整轮压到 93 秒后，前面用例的写入全都还在窗口内，
于是它一进门就被**全站闸门**（不是演示闸门）挡成 429 —— 断言本身没错，是用例之间没隔离。

test_v10_demo_reuse_not_rate_limited 的 docstring 其实早就写明了这个坑：
「不要去调小 RATE_LIMIT_PER_MIN……前面的用例早就把全站桶用光，429 来自全站闸门而非演示闸门」。
这里把那条经验固化成夹具，而不是去改任何一个既有断言。

只清「跨用例残留」，不清用例内部自己造的状态：夹具在每个 test 函数**开始前**跑一次，
用例内 `_DEMO_RL[...] = [...]` 灌满桶再断言 429 的写法完全不受影响。

【第二条隔离：测试必须与开发者本机真实凭证无关】
2026-12-05 真实事故：把真实 Access Secret 写进 backend/.env 之后，产品代码一行没改，
111 绿当场变 5 红 —— `zhihu_api.configured()` 变 True，热榜广场「未配置 → 灌演示语料」
分支不再触发，5 个热榜用例断言 total==0。评委配上自己的凭证跑 pytest 也会看到同样的红。
所以在导入任何 backend 模块**之前**把凭证类环境变量钉死为空：
`load_dotenv` 默认 override=False，不会覆盖已存在的键（空串也算存在）。
这同时保证离线用例永远不会真打知乎/大模型接口，不会消耗任何真实额度。
需要「已配置」分支的用例一律用 monkeypatch 显式打开，不依赖本机 .env。
"""
import os
import tempfile

for _k in ("ZHIHU_ACCESS_SECRET", "ZHIHU_APP_ID", "ZHIHU_APP_KEY", "ZHIHU_OAUTH_REDIRECT_URI", "LLM_API_KEY"):
    os.environ[_k] = ""

# 测试库与生产库严格分离，且在导入任何 backend 模块之前定死。
# （test_saas.py 里也有同样一段历史代码；这里补一份是为了让**其它**测试文件
#  单独跑 / 先跑时也拿到同一个独立测试库，而不是依赖收集顺序。）
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.gettempdir(), "radar_test.db").replace("\\", "/"))
os.environ.setdefault("JWT_SECRET", "test-secret-key-at-least-32-bytes-long-xx")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "100000")

import pytest


@pytest.fixture(scope="session")
def c():
    """共享 TestClient。test_saas.py 另有 module 级同名夹具，互不影响。"""
    from fastapi.testclient import TestClient
    from backend.saas.main import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_rate_buckets():
    from backend.saas import main as _main
    from backend.saas import routers as _routers

    with _main._lock:
        _main._hits.clear()
    with _routers._DEMO_RL_LOCK:
        _routers._DEMO_RL.clear()
    yield
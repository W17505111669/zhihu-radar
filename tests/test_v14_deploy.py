"""V14 部署就绪度闸门：生产判定唯一口径 / 镜像不带开发库 / 反代下限流不坍缩。

这些断言只读源码与配置文件，不起服务、不调接口、不跑采集。
每一条都对应一次真实审计发现，红了说明部署契约被改坏了。
"""
import importlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def test_no_exact_production_string_comparison_left():
    """历史 fail-open：config 归一化判生产、routers 用精确 == 'production'。
    平台注入 ENV=prod / Production / 带空格时业务守卫会按 dev 放行。全站不得再有精确比较。"""
    for p in (ROOT / "backend").rglob("*.py"):
        if "__pycache__" in str(p):
            continue
        t = p.read_text(encoding="utf-8")
        assert not re.search(r"""settings\.ENV\s*[!=]=\s*['"]production['"]""", t), p


def test_is_prod_normalizes_case_alias_and_whitespace(monkeypatch):
    """prod / Production / ' production ' 都必须判成生产；dev / 空串必须判成开发。"""
    import backend.saas.config as cfg
    strong = "ABCDEFGHIJ0123456789abcdefghijkl"   # ≥32 字符且 ≥10 种字符，非占位串
    cases = {"production": True, "prod": True, "Production": True, "PROD": True,
             " production ": True, "\tProd\n": True,
             "dev": False, "": False, "development": False, "staging": False}
    for raw, want in cases.items():
        monkeypatch.setenv("ENV", raw)
        monkeypatch.setenv("JWT_SECRET", strong if want else "")
        m = importlib.reload(cfg)
        assert m.settings.IS_PROD is want, (raw, m.settings.IS_PROD)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("JWT_SECRET", "")
    importlib.reload(cfg)


def test_production_rejects_weak_secret(monkeypatch):
    """ENV=production 且密钥空/弱/公开占位 → import 期直接拒绝启动（fail-closed，不是跑起来再 500）。"""
    import backend.saas.config as cfg
    for bad in ("", "short", "please-change-me", "your-secret-key", "a" * 40):
        monkeypatch.setenv("ENV", "production")
        monkeypatch.setenv("JWT_SECRET", bad)
        try:
            importlib.reload(cfg)
        except RuntimeError:
            continue
        raise AssertionError(f"弱密钥被放行: {bad!r}")
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("JWT_SECRET", "")
    importlib.reload(cfg)


def test_dockerignore_excludes_dev_database():
    """实测开发库 138.6 MiB / 113 组织 / 27 陈旧账号，绝不能进镜像。
    注意 Docker 忽略模式 `*` 不跨 `/`，所以 `*.db` 挡不住 backend/data/radar.db。"""
    t = _read(".dockerignore")
    lines = {ln.strip() for ln in t.splitlines() if ln.strip() and not ln.startswith("#")}
    assert "backend/data/" in lines or "**/*.db" in lines
    assert "backend/.env" in lines
    assert "**/__pycache__/" in lines, "子目录 pycache 必须用 **/ 才挡得住"


def test_dockerfile_deploy_contract():
    """监听 0.0.0.0 + 读 $PORT + 开 proxy-headers + 生产默认 + 非 root + 健康检查。

    2026-12-06 契约更新（不是放水）：CMD 从 `${PORT}` 改成 `${PORT:-8000}`。
    平台不注入 PORT 时，旧写法会把空串传给 --port 直接启动失败；带默认值才是真契约。
    断言相应改为「必须从环境变量取 PORT，允许带 :- 默认值」，仍然拒绝写死端口。
    """
    t = _read("Dockerfile")
    assert "--host 0.0.0.0" in t
    assert re.search(r"\$\{PORT(:-[^}]*)?\}", t), "端口必须取自 $PORT（可带 :- 默认值），不得写死"
    assert re.search(r"\$\{FORWARDED_ALLOW_IPS(:-[^}]*)?\}", t), "转发方白名单必须可注入"
    assert "--proxy-headers" in t and "--forwarded-allow-ips" in t
    assert "ENV=production" in t
    assert "USER radar" in t
    assert "HEALTHCHECK" in t and "/api/health" in t
    assert "postgresql" not in t.lower(), "requirements 无 PG 驱动，别在镜像里建议换 PG"


def test_requirements_fully_pinned():
    """平台侧构建必须可复现：运行时依赖一律 ==，不允许 >= 漂版本。"""
    for ln in _read("backend/requirements.txt").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        assert "==" in ln, ln


def test_rate_limit_uses_real_client_ip_behind_proxy():
    """uvicorn 开 proxy-headers 后 client.host 已是真实评委 IP；
    应用自身的 XFF 采信仍必须只对可信反代开放，否则任何人伪造头就能绕过限流。"""
    t = _read("backend/saas/main.py")
    assert "TRUSTED_PROXIES" in t
    assert "x-forwarded-for" in t.lower()


def test_ci_runs_the_whole_suite_not_one_module():
    """CI 曾长期只跑 tests/test_saas.py —— 200 项里只跑 115 项。

    部署契约、真实/演示溯源分界、固定评委账号、V16 诚实性闸门全都不在 CI 内，
    等于「有 CI」是句空话。这条把「跑全套 + 跑语料一致性」钉成契约。
    另：tests 共用固定临时库，**禁止**在 CI 里加 -n/xdist 并行。
    """
    t = _read(".github/workflows/ci.yml")
    assert re.search(r"pytest\s+tests\s+-q", t), "CI 必须跑整套 tests，不能只跑单个模块"
    assert "pytest tests/test_saas.py" not in t, "只跑 test_saas 会漏掉 85 项闸门"
    assert "check_corpus_snapshot.py" in t, "语料快照一致性必须进 CI"
    # 只看真正执行的 run 行：注释里出现「pytest-xdist」是说明为什么禁止并行，不是启用它
    runs = "\n".join(ln for ln in t.splitlines()
                     if ln.strip().startswith("run:") or ln.strip().startswith("python -m pytest"))
    assert not re.search(r"-n\s+\d|xdist", runs), "共用临时库，并行会互相破坏"
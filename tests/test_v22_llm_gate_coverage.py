"""V22 · 全站大模型预算闸门的**覆盖率**契约（2026-12-06 ast 全路由扫描坐实两个绕过口）。

沙盒升到 pro(5000/月) 之后，「按组织配额」不再是安全边界：
`/auth/demo-login` 无鉴权，且 prune 清沙盒会连 UsageRecord 一起删 → 换沙盒即归零。
唯一兜底是全站 `llm_budget` 表（无 org_id，prune 碰不到）。

**但闸门只有被读到才算数。** 实测发现 `/monitors/{id}/run` 与 `/mentions/{id}/retry`
两条路由压根没有 `_need_quota`，services 侧只查 `quota_left`（组织），
于是匿名者可以循环打这两条无限烧主办方的付费 Key —— 计数一直涨，这条路从来不读。

本用例把「每个会调大模型的路由都必须两道闸门齐全」钉成 CI 契约，
以后新增 LLM 路由忘了加闸门会直接变红，而不是等公网被刷才发现。
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROUTERS = ROOT / "backend/saas/routers.py"

# 这三条把闸门下沉到 services（批量循环里按剩余额度截断），
# 路由层仍必须有入口闸门；两边缺一不可。
DELEGATED = {"run_monitor", "deep_harvest", "retry_mention"}


def _llm_routes() -> list[tuple[str, str, bool, bool]]:
    src = ROUTERS.read_text(encoding="utf-8")
    tree = ast.parse(src)
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        decs = [ast.get_source_segment(src, d) or "" for d in node.decorator_list]
        if not any(d.startswith("api.") for d in decs):
            continue
        seg = ast.get_source_segment(src, node) or ""
        if "_cfg()" not in seg and "chat_json" not in seg:
            continue
        out.append((node.name, decs[0], "_need_quota" in seg, "record_usage" in seg))
    return out


def test_every_llm_route_has_quota_gate():
    routes = _llm_routes()
    assert len(routes) >= 10, f"LLM 路由识别数异常（{len(routes)}），判据可能失效"
    missing = [n for n, _d, q, _r in routes if not q]
    assert not missing, f"这些大模型路由没有 _need_quota，会绕过全站预算闸门：{missing}"


def test_monitor_run_and_retry_are_gated():
    """两条实测绕过口单独钉死，防止回归。"""
    src = ROUTERS.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in ("run_monitor", "retry_mention"):
            seg = ast.get_source_segment(src, node) or ""
            assert "_need_quota(db, org" in seg, f"{node.name} 缺入口闸门"


def test_delegated_routes_still_gated_at_entry():
    routes = {n: (q, r) for n, _d, q, r in _llm_routes()}
    for name in DELEGATED:
        assert name in routes, f"{name} 不再是 LLM 路由？判据需复核"
        assert routes[name][0], f"{name} 入口闸门缺失"


def test_global_budget_table_has_no_org_id():
    """llm_budget 必须无 org_id —— 有的话 prune 的 delete 会连带清掉，闸门随沙盒归零。

    注意：本表的 docstring 里**正好在解释「为什么不挂 org_id」**，
    直接对源码文本做 `"org_id" not in seg` 会被自己的说明文字判红。
    必须先剥掉 docstring 再看列定义（本项目第三次踩这类「文本自满足/自误伤」的坑）。
    """
    src = (ROOT / "backend/saas/models.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls = next((n for n in ast.walk(tree)
                if isinstance(n, ast.ClassDef) and n.name == "LlmBudget"), None)
    assert cls is not None, "找不到 LlmBudget 表"
    body = cls.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    cols = "\n".join(ast.get_source_segment(src, st) or "" for st in body)
    assert 'llm_budget' in cols
    assert "org_id" not in cols, "llm_budget 不得带 org_id，否则会被沙盒清理连带删除"
    assert "ForeignKey" not in cols, "llm_budget 不得挂任何外键，否则级联删除会波及它"


def test_global_budget_is_configurable_and_bounded():
    src = (ROOT / "backend/saas/config.py").read_text(encoding="utf-8")
    assert 'LLM_MONTHLY_BUDGET = int(os.getenv("LLM_MONTHLY_BUDGET"' in src
    from backend.saas.config import settings
    assert settings.LLM_MONTHLY_BUDGET > 0
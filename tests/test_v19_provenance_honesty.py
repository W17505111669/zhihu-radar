"""V19 · 溯源诚实性回归（2026-12-06 对抗审查坐实的 5 个真实缺陷，逐条钉死）。

这些不是「风格」用例，每一条都对应一次**已经在产品里发生的虚假陈述**：
  ① 纯虚构素材生成的长文被盖上「素材取自真实采集语料」——is_demo_row 收到元组静默判 False。
  ② /pr-redteam?demo=true 把原创虚构战报写进**真实语料组织**的历史，无任何拦截。
  ③ 情感 / 风险 / 真实性三列全是大模型判定，UI 上却没有任何来源标注。
  ④ 1603 位真实具名答主里 641 位被列进「⚠ 法务取证监控」，简报建议 24h 内公证存证。
  ⑤ 评论徽标只印知乎接口声明的总数（顶卡 3705），本地实际只有 3 条。

源码断言一律先剥掉 docstring 与注释（_code），否则用例会被自己的说明文字喂饱——
这个坑本项目已经踩过两次（V18 的 pytest-xdist 注释、CI 契约用例）。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _code(p: Path) -> str:
    """只留可执行代码：剥掉模块/函数/类的 docstring 与整行注释。"""
    src = p.read_text(encoding="utf-8")
    drop: set[int] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            b = getattr(node, "body", [])
            if b and isinstance(b[0], ast.Expr) and isinstance(b[0].value, ast.Constant) \
                    and isinstance(b[0].value.value, str):
                drop.update(range(b[0].lineno, b[0].end_lineno + 1))
    return "\n".join(ln for i, ln in enumerate(src.splitlines(), 1)
                     if i not in drop and not ln.lstrip().startswith("#"))


def _real_org(c, tag):
    r = c.post(f"/api/v1/auth/real-login?sandbox={tag}")
    assert r.status_code == 200, r.text
    d = r.json()
    return {"Authorization": f"Bearer {d['token']}", "X-Org-Id": str(d["org_id"])}, d["org_id"]


def _demo_org(c, tag):
    r = c.post(f"/api/v1/auth/demo-login?sandbox={tag}").json()
    return {"Authorization": f"Bearer {r['token']}", "X-Org-Id": str(r["org_id"])}, r["org_id"]


@pytest.fixture
def offline_cfg(monkeypatch):
    """钉死无 LLM：pytest 会加载 backend/.env 的真实 Key，不钉死这些用例可能偷偷打真实大模型。
    （与 test_saas.py 同名 fixture 一致；fixture 不跨模块共享，这里必须自带一份。）"""
    from backend.saas import routers
    from backend.llm import LLMConfig
    monkeypatch.setattr(routers, "_cfg", lambda: LLMConfig(api_key=""))


# ---------------- ① is_demo_row 必须 fail-closed ----------------

def test_is_demo_row_rejects_wrong_shape():
    """形状不对时响亮失败，绝不静默返回「不是演示」。"""
    from backend.saas.quality import is_demo_row
    for bad in (({"external_id": "corpus-x"}, 3), None, 42, "corpus-x", object()):
        with pytest.raises(TypeError):
            is_demo_row(bad)


def test_is_demo_row_prefix_criterion():
    from backend.saas.quality import is_demo_row
    assert is_demo_row({"external_id": "corpus-dji-1"}) is True
    assert is_demo_row({"external_id": "demo-mon-0"}) is True
    assert is_demo_row({"external_id": "1234567890"}) is False
    # 缺失 external_id 的行不算演示（真实行 external_id 恒为接口 ContentID）
    assert is_demo_row({}) is False


def test_growth_unwraps_related_tuple():
    """growth.py 的 `_related` 返回 (mention, hit) 元组，必须取 [0] 再判来源。"""
    src = _code(ROOT / "backend/saas/growth.py")
    assert "is_demo_row(x[0])" in src, "元组必须解包后再判 is_demo_row"
    assert "is_demo_row(x)" not in src, "整个元组传进去会恒判 False（旧缺陷）"


# ---------------- ② 真实组织禁止演示红队写入 ----------------

def test_real_org_rejects_demo_redteam(c, offline_cfg):
    H, _ = _real_org(c, "b190000000001")
    r = c.post("/api/v1/pr-redteam", headers=H,
               json={"demo": True, "intensity": "normal", "draft": "我们高度重视用户反馈。"})
    assert r.status_code == 400, f"真实语料组织必须拒绝虚构战报写入，实际 {r.status_code}: {r.text[:200]}"
    assert "虚构" in r.text or "演示" in r.text


def test_demo_org_still_allows_demo_redteam(c, offline_cfg):
    """拦截只针对真实组织；离线演示组织的演示通道必须仍然可用。"""
    H, _ = _demo_org(c, "b190000000002")
    r = c.post("/api/v1/pr-redteam", headers=H,
               json={"demo": True, "intensity": "normal", "draft": "我们高度重视用户反馈。"})
    assert r.status_code == 200, r.text[:300]


def test_redteam_history_carries_demo_flag():
    """历史投影必须带 demo 字段，前端才分得清哪条是虚构战报。"""
    src = _code(ROOT / "backend/saas/ammo.py")
    assert '"demo": bool(res.get("demo"))' in src
    js = (ROOT / "webapp/pages.js").read_text(encoding="utf-8")
    assert "演示 · 原创虚构" in js and "大模型压测" in js
    assert "<th>来源</th>" in js


def test_no_element_passed_as_E_textcontent():
    """E(t, c, x) 的第三参走 textContent —— 传元素会被字符串化成 [object HTMLSpanElement]。

    真实翻车（本轮浏览器核验当场抓到）：压测历史的「来源」列写成
    `E("td", null, badge(...))`，整列渲染成 [object HTMLSpanElement]。
    徽标必须先建空元素再 append。这里对整个 webapp 扫一遍，杜绝同类写法。
    """
    import re
    # 第三参里在 badge( 之前不得出现任何括号，否则匹配会越过 E() 的右括号
    # 误伤 `E("div","x", ev.name), riskBadge(...)` 这种正确的兄弟参数写法。
    bad = re.compile(r'E\(\s*"[a-zA-Z0-9]+"\s*,\s*[^,()]*,\s*[^()]*\b(?:badge|sentiBadge|riskBadge|srcBadge|modelBadge)\(')
    for p in sorted((ROOT / "webapp").glob("*.js")):
        for i, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if ln.lstrip().startswith("//"):
                continue
            assert not bad.search(ln), f"{p.name}:{i} 把元素塞进了 E() 的 textContent 参数：{ln.strip()[:120]}"


# ---------------- ③ 模型判定列必须标注来源 ----------------

def test_ui_marks_model_judged_columns():
    js = (ROOT / "webapp/pages.js").read_text(encoding="utf-8")
    assert "const MODEL_TIP" in js and "非知乎官方标记" in js
    # V23：第二参传条目本身。离线演示语料的标签是语料作者写定的，没经过大模型，
    # 不传条目就只能落到聚合口径，演示条目会被误标成「大模型自动判定」。
    assert "const sentiBadge = (s, m) => modelBadge(" in js
    assert "const riskBadge = (r, m) => modelBadge(" in js
    assert "DEMO_TAG_TIP" in js and "AGG_TIP" in js
    # 真实性徽标三处渲染点全部走 authBadges，不再用裸 badge
    assert 'badge("r-medium", authLabel[' not in js
    assert 'badge("r-medium", { suspected_ad' not in js
    # 提及列表页常驻声明：对真实与演示两种来源都成立，不以偏概全
    assert "情感、风险、真实性三列非知乎官方标记" in js
    assert "真实采集条目由大模型判定，离线演示条目为语料预设标签" in js


# ---------------- ④ KOL 名单不得指控真实具名作者 ----------------

def test_kol_labels_are_not_accusatory(c):
    H, _ = _real_org(c, "b190000000003")
    d = c.get("/api/v1/intelligence/kols", headers=H).json()
    assert d["ok"]
    assert set(d["lists"]) == {"pr_priority", "seeding_candidates", "legal_watch"}, "键名是对外契约，不动"
    for lab in d["list_labels"].values():
        assert "法务" not in lab and "取证" not in lab, f"标签不得含指控性措辞：{lab}"
    disc = d.get("list_disclaimer") or ""
    assert "大模型" in disc and "事实认定" in disc and "人工复核" in disc
    for k in d["lists"]["legal_watch"]:
        assert "大模型标注" in k["reason"], k["reason"]
        assert "人工复核" in k["reason"]
        assert "法务" not in k["reason"] and "取证" not in k["reason"]
        # 样本量必须可见：1/66 和 40/66 是完全不同的证据强度
        assert f"/{k['posts']} 篇" in k["reason"]


def test_kol_export_carries_disclaimer(c):
    H, _ = _real_org(c, "b190000000004")
    for key in ("legal_watch", "all"):
        md = c.get(f"/api/v1/intelligence/kols/export?list={key}", headers=H).text
        assert "事实认定" in md and "人工复核" in md, f"{key} 导出缺免责声明"
        assert "法务取证监控" not in md


def test_briefing_legal_sop_requires_human_review():
    """简报不得建议仅凭模型标记就公证存证。"""
    src = _code(ROOT / "backend/saas/briefing.py")
    assert "法务取证与证据固定" not in src
    assert "人工复核" in src
    assert '"legal_watch": "软广水军线索（待人工复核）"' in src
    intel = _code(ROOT / "backend/saas/intelligence.py")
    assert '"legal_watch": "⚠ 软广水军线索 · 待人工复核"' in intel
    js = (ROOT / "webapp/intel.js").read_text(encoding="utf-8")
    assert "法务取证监控" not in js
    assert "d.list_disclaimer" in js, "前端免责声明必须与后端同源，不能各写一份"


# ---------------- ⑤ 评论徽标区分「接口声明」与「本地已载入」 ----------------

def test_comment_chip_separates_declared_and_loaded():
    js = (ROOT / "webapp/pages.js").read_text(encoding="utf-8")
    assert "function commentChip(n, m)" in js, "徽标必须拿得到 mention 才能知道本地条数"
    assert "已载入" in js and "（知乎声明）" in js
    # 三个渲染点全部传入 mention
    assert "commentChip(cc, m)" in js and "commentChip(occ, o)" in js
    assert "commentChip(cc))" not in js and "commentChip(occ))" not in js
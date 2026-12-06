"""V21 · 前端完整性回归（2026-12-06 用户实拍 6 张截图逐条坐实后钉死）。

用户原话：「评委体验时一定要是一个完美的可直接使用的商业化产品，而不是这种半成品」。
每一条用例对应一处**真实点不出东西 / 看着不像能用**的界面：
  ① 热榜分类条无条件铺开 7 个演示分类 → 真实语料组织点哪个都是「没有匹配的话题」。
  ② 空态只写「没有匹配的话题」，不说是被哪个筛选挡住的，也没有回到全部的入口。
  ③ 危机烈度未选中项是白底浅边，看着像静态标签（用户：「只有一个选项」）。
  ④「⚡ 载入大疆炸机实战案例」点下去**直接开跑**一轮 7 次大模型调用的真实压测，
     且用的是用户还没选的默认烈度；烈度选择器还排在启动按钮**下面**。
  ⑤ KOL 四格指标窄屏降成 2×2，每格 193px 只装一个「66」，看着像没对齐。
  ⑥ 外链 target=_blank 不带 rel=noopener noreferrer（反向 tabnabbing）。

源码断言先剥 docstring/注释，避免用例被自己的说明文字喂饱。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGES = (ROOT / "webapp/pages.js").read_text(encoding="utf-8")
INTEL_JS = (ROOT / "webapp/intel.js").read_text(encoding="utf-8")
INTEL_CSS = (ROOT / "webapp/intel.css").read_text(encoding="utf-8")


def _code(p: Path) -> str:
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


# ---------------- ① 热榜分类只列本组织真有话题的 ----------------

def test_hot_categories_only_ones_with_rows(c):
    """真实语料组织未拉热榜时，分类条不得铺开 7 个永远点空的演示分类。"""
    H, _ = _real_org(c, "c200000000001")
    d = c.get("/api/v1/hot-topics?limit=5", headers=H).json()
    from backend.saas import seed_corpus
    if not d["total"]:
        assert d["categories"] == [], f"库空却给出分类按钮：{d['categories']}"
    else:
        assert not (set(d["categories"]) - set(seed_corpus.HOT_CATEGORIES) - {"知乎热榜"})
    src = _code(ROOT / "backend/saas/routers.py")
    assert "cats = [c for c in seed_corpus.HOT_CATEGORIES if c in real_cats]" in src


def test_hot_empty_state_offers_reset():
    assert "查看全部话题" in PAGES
    assert "没有话题" in PAGES and "本空间还没有热榜话题" in PAGES
    assert 'list.append(E("div", "empty", "没有匹配的话题"))' not in PAGES


# ---------------- ③ 危机烈度必须是可见的三选一 ----------------

def test_intensity_selector_is_visible_radio_group():
    assert 'role", "radio"' in PAGES and 'aria-checked' in PAGES
    assert "rt-int-dot" in PAGES
    assert "危机烈度（三选一" in PAGES
    assert "rt-int-desc" in PAGES
    css = (ROOT / "webapp/styles.css").read_text(encoding="utf-8")
    assert ".rt-int-dot{" in css and ".rt-int.on .rt-int-dot{" in css
    assert ".rt-int-desc{" in css


def test_intensity_precedes_launch_button():
    """烈度选择器必须排在启动按钮之前，否则用户拿默认烈度跑掉一轮。"""
    i_int = PAGES.index('full.append(E("label", "fl", "危机烈度')
    i_row = PAGES.index("full.append(row);")
    assert i_int < i_row, "烈度选择器排到了启动按钮后面"


# ---------------- ④「载入案例」只填表，不自动开跑 ----------------

def test_load_case_does_not_autorun():
    m = re.search(r"load\.onclick = \(\) => \{(.*?)\n      \};", PAGES, re.S)
    assert m, "找不到载入案例 handler"
    body = m.group(1)
    assert "run()" not in body, "「载入案例」不得直接发起真实压测（每轮 7 次大模型调用）"
    assert "draft.value = DJI_CASE.draft" in body and "facts.value = DJI_CASE.facts" in body


# ---------------- ⑤ KOL 四格指标窄屏仍是一行四列 ----------------

def test_kol_metrics_stay_four_columns_on_narrow():
    narrow = INTEL_CSS.split("@media(max-width:560px)")[1]
    assert ".in-kol-nums{grid-template-columns:repeat(4,1fr)" in narrow
    assert ".in-kol-nums{grid-template-columns:1fr 1fr}" not in narrow


# ---------------- ⑥ 外链一律 rel=noopener noreferrer ----------------

def test_external_links_have_rel():
    for name, js in (("pages.js", PAGES), ("intel.js", INTEL_JS)):
        for i, ln in enumerate(js.splitlines(), 1):
            if 'target = "_blank"' in ln:
                assert "noopener noreferrer" in ln, f"{name}:{i} 外链缺 rel=noopener noreferrer"


# ---------------- 本地 live 预览：只注入白名单键，且不打印值 ----------------

def test_serve_staging_live_flag_is_whitelisted():
    src = _code(ROOT / "scripts/_serve_staging.py")
    assert '"--live"' in src
    assert 'for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "ZHIHU_ACCESS_SECRET")' in src
    # 绝不打印密钥值：只打印键名
    assert 'print("live 模式已注入（值不打印）：' in src
    assert "src[k]" in src and 'print(src' not in src
    # 默认路径仍然剥离密钥，保证零成本核验
    assert 'os.environ.pop("LLM_API_KEY", None)' in src


# ---------------- ⑦ 整页等待态必须有文字，不能只有一个转圈 ----------------

def test_full_page_wait_states_have_text():
    """纯 .spinner 的 innerText 为空 —— 用户看到的是「点了没反应」。"""
    for msg in ("正在扫描知乎高潜问题", "正在深挖该问题的真实回答并归纳阵营",
                "载入热榜话题中…", "载入提及明细中…"):
        assert msg in PAGES, f"等待态缺文字说明：{msg}"
    # V25n：深挖等待态原文案是「真实高赞回答」。问题回答接口未返回赞同数，无从判断高赞，
    # 那是替产品打它兑现不了的包票。改文案不是放松本闸门——等待态仍必须有文字，
    # 且这一行不得再出现「高赞」。
    # 注意范围：品牌长文与评论区确实带接口返回的真实赞同，那些地方的「高赞」是有据的，
    # 不能一刀切全文件禁词——那会把有据的表述也判死，是另一种量具坏掉。
    spin = next((l for l in PAGES.splitlines() if "正在深挖" in l), None)
    assert spin, "没定位到深挖等待态渲染行"
    assert "高赞" not in spin, "深挖等待态仍声称「高赞」，而该接口未返回赞同数"
    # 这四处不得再退回裸 spinner 的 innerHTML 写法
    assert 'out.innerHTML = "<div class=\'spinner\'></div>";\n        try {\n          try {\n            const r = await C.post("/deep-dive"' not in PAGES
    assert 'card.innerHTML = "<div class=\'spinner\'></div>";' not in PAGES


# ---------------- ⑧ 改环境变量不得顺手清掉保活定时 ----------------

def test_env_script_restores_timer_scale():
    """UpdateCloudRunServerConfig 会**静默丢弃** TimerScale/OperationMode。

    真实翻车（2026-12-06 当场）：注入密钥后 07:30–20:00 的保活定时被清成 []，
    评委又会撞 50–76 秒冷启动。脚本必须记住这两项、读回、用 Items 补回。
    """
    src = _code(ROOT / "scripts/set_cloudrun_env.py")
    assert 'keep_mode = cfg.get("OperationMode")' in src
    assert 'keep_timer = cfg.get("TimerScale")' in src
    assert "SubmitServerConfigChangeDiff" in src
    assert '{"Key": "TimerScale", "TimerScale": keep_timer}' in src
    assert "保活定时补回后读回仍不一致" in src
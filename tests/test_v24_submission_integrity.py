"""V24 · 提交包自洽性 + 真实性字段全链路投影的契约（2026-12-06 晚，五路审计 + 逐条反驳后钉死）。

两条最值钱的教训：

**① 提交包缺一个文件，评委跑 pytest 直接 error —— 不是「少个文件」那么轻。**
`test_v21_ui_completeness._code()` 第一行就是 `p.read_text(...)`，无存在性兜底；
它硬读 `scripts/_serve_staging.py`，而该脚本当时不在 `build_package.INCLUDE` 里。
`prepare_public_repo.py` 的 ADD 早已为公开仓补过，提交包白名单没同步。
本用例把「凡被测试硬读的仓库文件，必须在提交包白名单里」钉成 CI 契约。

**② 真实性字段被四道投影逐层吞掉，屏幕上只剩绿标「真实采集」。**
数据流：`routers._EV_KEEP` → `intelligence.post_meta` → `intel.evidenceMention` → 渲染点。
四道缺一处，危机卡 / Battlecard / VOC / KOL / 副驾驶引证就零真实性标注 ——
一条疑似软广只挂「真实采集」绿标，**比不标更易误读**。
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "webapp"
PAGES = (WEB / "pages.js").read_text(encoding="utf-8")
INTEL = (WEB / "intel.js").read_text(encoding="utf-8")
COPILOT_JS = (WEB / "copilot.js").read_text(encoding="utf-8")
AUTH_KEYS = ("authenticity", "ad_ratio", "ad_evidence", "has_ad_component", "authenticity_reason")


# ---------------- ① 被测试硬读的文件必须在提交包白名单里 ----------------

def _manifest() -> set[str]:
    """INCLUDE 逐条 + GLOBS 展开。只读 INCLUDE 会把 backend/saas/*.py 全判成缺失。"""
    src = (ROOT / "scripts/build_package.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    out: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "INCLUDE" in names:
            for el in ast.walk(node.value):
                if isinstance(el, ast.Constant) and isinstance(el.value, str):
                    out.add(el.value)
        if "GLOBS" in names:
            for el in ast.walk(node.value):
                if isinstance(el, ast.Constant) and isinstance(el.value, str):
                    for p in ROOT.glob(el.value):
                        if p.is_file():
                            out.add(p.relative_to(ROOT).as_posix())
    return out


def _hard_read_paths() -> set[str]:
    """扫 tests/ 里 ROOT / "..." 形式的硬读路径（这些文件缺了就是 FileNotFoundError）。"""
    found: set[str] = set()
    pat = re.compile(r'ROOT\s*/\s*"([^"]+)"(?:\s*/\s*"([^"]+)")?')
    for f in sorted((ROOT / "tests").glob("test_*.py")):
        for m in pat.finditer(f.read_text(encoding="utf-8")):
            p = m.group(1) if not m.group(2) else m.group(1) + "/" + m.group(2)
            if (ROOT / p).is_file():
                found.add(p)
    return found


def test_every_hard_read_file_is_in_package():
    man = _manifest()
    missing = sorted(p for p in _hard_read_paths() if p not in man)
    assert not missing, (
        "这些文件被测试硬读却不在提交包白名单里，评委解压后跑 pytest 会 FileNotFoundError：\n  "
        + "\n  ".join(missing))


def test_authenticity_gate_tests_are_shipped():
    man = _manifest()
    for f in ("tests/test_v22_authenticity_rubric.py", "tests/test_v23_ui_async_guards.py",
              "tests/test_v22_llm_gate_coverage.py", "tests/test_v19_provenance_honesty.py"):
        assert f in man, f"{f} 未进提交包——最关键的闸门被静默丢掉"


def test_license_and_recompute_scripts_are_shipped():
    man = _manifest()
    assert "LICENSE" in man, "公开仓有 MIT，提交包却没有授权条款"
    for f in ("scripts/rejudge_authenticity.py", "scripts/validate_real_corpus.py"):
        assert f in man, f"{f} 被代码/文档点名可零额度复算，包内找不到就是空口承诺"
        assert (ROOT / f).is_file(), f"{f} 在工作区就不存在"


def test_manifest_entries_all_exist():
    for rel in sorted(_manifest()):
        assert (ROOT / rel).exists(), f"白名单列了不存在的文件：{rel}"


# ---------------- ② 真实性五键必须穿过全部四道投影 ----------------

def test_ev_keep_carries_authenticity_keys():
    src = (ROOT / "backend/saas/routers.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    seg = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_EV_KEEP" for t in node.targets):
            seg = ast.get_source_segment(src, node.value) or ""
    assert seg, "找不到 _EV_KEEP"
    for k in AUTH_KEYS:
        assert f'"{k}"' in seg, f"_EV_KEEP 漏 {k}，五条证据链的真实性会被第一道投影吞掉"


def test_post_meta_carries_authenticity_keys():
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    i = src.index("def post_meta(")
    j = src.index("\ndef ", i + 1)
    body = src[i:j]
    for k in AUTH_KEYS:
        assert f'"{k}"' in body, f"post_meta 漏 {k}"
    # ad_ratio 缺列必须给 None，不是 0.0（None＝未记录，0.0＝一条推广都没有）
    assert '"ad_ratio": getattr(m, "ad_ratio", None)' in body


def test_evidence_mention_carries_authenticity_keys():
    i = INTEL.index("function evidenceMention(q)")
    body = INTEL[i:INTEL.index("\n  }", i)]
    for k in AUTH_KEYS:
        assert f"{k}: q.{k}" in body, f"evidenceMention 漏 {k}（第四道吞键点）"
    # 绝不默认 false/0：那会把「未记录」说成「没有推广」
    assert "has_ad_component: q.has_ad_component || false" not in body
    assert "ad_ratio: q.ad_ratio || 0" not in body


def test_all_evidence_render_sites_draw_authenticity():
    # intel：quoteRow + paintEvidence 手搓分支（回拉失败 / Battlecard 走这条）
    assert INTEL.count('pick("authBadges"') >= 2, "intel 的两处渲染点没都补上"
    # pages：mentionEl / mentionDetail / 热榜观点 / drillRow 四处
    assert PAGES.count("authBadges(") >= 5, "pages 下钻列表 drillRow 漏了真实性徽标"
    i = PAGES.index("function drillRow(m, C)")
    assert "authBadges(m)" in PAGES[i:PAGES.index("\n  }", i)]
    # copilot 引证卡
    assert "authBadges" in COPILOT_JS, "副驾驶引证卡零真实性标注"


def test_copilot_materials_tell_model_about_ads():
    src = (ROOT / "backend/saas/copilot.py").read_text(encoding="utf-8")
    assert "def _auth_tag(" in src
    assert "{_auth_tag(m)}" in src, "_materials 没把真实性喂给模型"
    assert "模型推断非事实认定" in src


# ---------------- ③ 软标不得被 else-if 短路，也不得在 KOL 卡隐身 ----------------

def test_soft_tag_is_independent_if():
    i = PAGES.index("function authBadges(m)")
    body = PAGES[i:PAGES.index("\n  }", i)]
    assert '} else if (a === "real_user" && m.has_ad_component)' not in body, \
        "else-if 会把「反串/水军 + 含推广成分」的软标短路掉"
    assert 'if (m.has_ad_component && a !== "suspected_ad")' in body


def test_kol_carries_ad_component_dimension():
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    assert '"ad_component_posts": ad_posts' in src and '"ad_ratio_max": ad_max' in src
    assert "篇夹带推广成分" in src, "种草名单 reason 未提示夹带推广"
    # 前端 KOL 卡 + 高管战报都要有
    assert "含推广成分 " in INTEL and "k.ad_component_posts" in INTEL
    b = (ROOT / "backend/saas/briefing.py").read_text(encoding="utf-8")
    assert '"含推广成分"' in b and 'k.get("ad_component_posts")' in b


def test_kol_export_is_chinese_and_two_decimals():
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    assert "_SENTI_CN" in src
    assert "{tm['sentiment']}" not in src, "导出仍印 positive/negative/neutral 原值"
    assert "{k['avg_sentiment']:.2f}" in src, "导出平均情感仍是裸三位小数"


# ---------------- ④ 部署源必须真的干净（事后生成的 .pyc 也要扫） ----------------

def test_staging_build_purges_post_hoc_artifacts():
    src = (ROOT / "scripts/build_deploy_staging.py").read_text(encoding="utf-8")
    assert 'out.rglob("__pycache__")' in src, "只查白名单，扫不到预览事后生成的 __pycache__"
    assert '".pyc"' in src and "shutil.rmtree" in src


def test_verify_public_reads_demo_count_from_corpus():
    src = (ROOT / "scripts/verify_public.py").read_text(encoding="utf-8")
    assert "demo_total == 300" not in src, "写死 300 是快照常量，语料一调就假 FAIL"
    assert "want_demo" in src and 'seed_corpus.json' in src


def test_deploy_refuses_dirty_staging_dir():
    """--skip-build 时目录可能是上次预览留下的（含 __pycache__）。
    CLI 的 codeToZip 只忽略 logs/.git/node_modules，会把 .pyc 一并上传。
    """
    src = (ROOT / "scripts/deploy_cloudrun.py").read_text(encoding="utf-8")
    assert "暂存目录不干净，拒绝发布" in src
    assert '"__pycache__" in p.parts' in src


def test_inner_tooltip_wins_over_outer():
    """quoteRow 整行绑了 tip，行内真实性徽标也绑了 tip。
    不 stopPropagation 的话外层 handler 后跑并覆盖内层——
    悬停「疑似软广」徽标却显示「点击回拉完整原文」。
    """
    i = PAGES.index("function bindTip(el, linesFn)")
    body = PAGES[i:i + 700]
    assert body.count("e.stopPropagation()") >= 2


def test_kol_payload_stays_under_size_gate():
    """KOL 端点一次发 kols(20) + 三张名单(各 20) = 80 行，任何键都要付 80 次。
    真实性五键整段下发实测把它从 84.9 KB 推到 116 KB，撞穿 120 KB 闸门。
    裁剪必须只砍前端不渲染的部分，不能砍信息。
    """
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    i = src.index("def _ev_top(")
    body = src[i:src.index("def org_mentions(", i)]
    assert 'for k in ("ad_evidence", "authenticity_reason"):' in body
    assert 'meta.pop(k, None)' in body
    # 真实用户且无推广标记 → authBadges 返回 []，三键是死重量
    assert 'not meta.get("has_ad_component")' in body
    # 空值不发键
    assert 'for k in ("brand_name_hit", "ad_component_posts", "ad_ratio_max", "flagged_posts", "flag_share"):' in src
    # 排序与统计必须对缺键防御
    assert 'k.get("flagged_posts", 0)' in src


# ---------------- ⑤ 换源验收：会砍掉一半语料的地雷 + 第一屏文案 ----------------

def test_demo_criterion_is_prefix_never_isdigit():
    """真实 external_id 有一半是**负整数字符串**（站外内容哈希，如 -508373674409423609）。

    `"-508…".isdigit()` 为 False。任何「真实 ContentID 应该是纯数字」的校验或清洗
    都会当场砍掉一半真实语料。判据只能是「不以 DEMO_PREFIXES 开头」。
    本用例同时钉住代码口径与语料事实，两边任一漂移都响。
    """
    q = (ROOT / "backend/saas/quality.py").read_text(encoding="utf-8")
    i = q.index("def is_demo_row(")
    body = q[i:q.index("\ndef ", i + 1)]
    assert "isdigit" not in body, "is_demo_row 用 isdigit 判真实/虚构 —— 会砍掉全部负号 ContentID"
    assert "DEMO_PREFIXES" in body and "startswith" in body

    doc = json.loads((ROOT / "backend/saas/real_corpus.json").read_text(encoding="utf-8"))
    eids = []
    for v in doc["spaces"].values():
        for e in (v["entries"] if isinstance(v, dict) and "entries" in v else v):
            eids.append(str(e.get("external_id") or ""))
    assert eids, "随包真实语料为空"
    neg = [e for e in eids if e.startswith("-") and e[1:].isdigit()]
    assert len(neg) > len(eids) * 0.4, (
        f"负号 ContentID 只剩 {len(neg)}/{len(eids)} —— 语料被 isdigit 类清洗砍过，或换了批次")
    assert not any(e.startswith(("corpus-", "demo-")) for e in eids), "真实语料混进演示前缀"


def test_rejudge_keeps_analysis_model_intact():
    """重判脚本只改真实性一列，绝不能覆盖整份快照的主分析模型口径。

    写成 doc["analysis_model"] = cfg.model 会让「2959/2959 条由 qwen4-max 分析」
    这句留证在跑过一次重判后变成假话。
    """
    src = (ROOT / "scripts/rejudge_authenticity.py").read_text(encoding="utf-8")
    assert 'doc["analysis_model"]' not in src, "重判脚本覆盖了主分析模型字段"
    assert 'doc["authenticity_rejudge_model"]' in src, "重判模型没有独立留证字段"


def test_no_markdown_emphasis_in_plain_text_nodes():
    """E(t,c,x) 走 textContent，不解析 markdown。

    登录页边界说明曾写成 "两个入口的内容**都是真实历史快照**，…"，
    于是评委第一屏原样看到两对星号。文案里不许用 markdown 强调。
    """
    for name in ("app.js", "pages.js", "intel.js", "copilot.js"):
        for n, line in enumerate((WEB / name).read_text(encoding="utf-8").splitlines(), 1):
            s = line.strip()
            if s.startswith("//") or s.startswith("*") or s.startswith("/*"):
                continue
            # 只看字符串字面量里的 **，注释里的强调写法不受限
            for lit in re.findall(r'"([^"\n]*)"', line):
                assert "**" not in lit, f"{name}:{n} 文本节点里有 markdown 星号，会原样显示：{lit[:60]}"


def test_mobile_link_touch_target_is_tappable():
    """「原文 ↗」是真实语料最核心的入口动作，375px 下实测只有 40×16px。

    Apple HIG 44pt / Material 48dp。桌面 12px 字号不变，只在窄屏放大命中区。
    """
    css = (WEB / "styles.css").read_text(encoding="utf-8")
    # 扫**全部** 560 断点块：只取 rindex 会在后面新增断点块时找错块（本用例自己踩过）。
    blocks = [css[m.start():] for m in re.finditer(r"@media\s*\(\s*max-width:\s*560px\s*\)", css)]
    seg = ""
    for b in blocks:
        if "a.link{" in b:
            seg = b[b.index("a.link{"):b.index("}", b.index("a.link{"))]
            break
    assert seg, "窄屏没有给 a.link 补命中区"
    assert "min-height:36px" in seg or "min-height:44px" in seg
    assert "margin:-" in seg, "没有负 margin 抵消撑高，会改变桌面/窄屏行距"


def test_prepare_public_repo_script_is_shipped():
    assert "scripts/prepare_public_repo.py" in _manifest(), \
        "README 与上线手册点名发布脚本，提交包里却没有，发布流程无法复现"


def test_every_pytest_file_is_shipped():
    """比「被硬读的文件要在包里」更强：**每个 pytest 用例文件本身**都必须在包里。

    换源验收闸门 tests/test_v24_real_demo.py（20 项）就曾漏在包外——
    它不硬读任何 ROOT 路径，所以 _hard_read_paths 那条契约扫不到它。
    评委解压后跑 pytest 会少 20 项，而 README 报的总数对不上。
    （forge_test.py / guoren_test.py 是早期原型脚本，不匹配 test_*.py，本就不该进包。）
    """
    man = _manifest()
    missing = [f"tests/{p.name}" for p in sorted((ROOT / "tests").glob("test_*.py"))
               if f"tests/{p.name}" not in man]
    assert not missing, "这些 pytest 文件不在提交包白名单里：\n  " + "\n  ".join(missing)


def test_missing_author_never_gets_an_at_prefix():
    """接口没返回作者时，渲染成「@未返回」读起来像一个真叫这名字的账号。

    缺失就明说「作者未返回」，不带 @；也不许兜底成「@知乎用户」这种统一马甲。
    """
    for n, line in enumerate(PAGES.splitlines(), 1):
        if line.lstrip().startswith("//"):
            continue
        assert '|| "知乎用户"' not in line, f"pages.js:{n} 用「@知乎用户」兜底缺失作者"
        assert '"@" + (m.author || "未返回")' not in line, f"pages.js:{n} 缺失作者仍带 @ 前缀"
        assert '"@" + (o.author || "未返回")' not in line, f"pages.js:{n} 缺失作者仍带 @ 前缀"
        assert '"@" + (p.author || "未返回")' not in line, f"pages.js:{n} 缺失作者仍带 @ 前缀"
    assert PAGES.count('"作者未返回"') >= 4, "四个作者渲染点没有全部改成无 @ 的诚实措辞"
    assert '"@知乎用户"' not in COPILOT_JS and '|| "知乎用户"' not in COPILOT_JS

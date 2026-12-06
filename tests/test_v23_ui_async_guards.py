"""V23 · 前端异步/空态/来源标注的完整性契约（2026-12-06 多镜头审计 + 逐条反驳后钉死）。

用户原话：「你要再检查一下前端界面是否整齐美观，逐个测试前端所有按钮，
确保都能成功达到理想效果，而不是弹出报错或者只是一个半成品」。

本轮坐实的都是**慢网 / 连点 / 切页 / 真实数据接入**才会暴露的半成品：
  ① 一问多答 / 答主画像 / 热榜阵营深挖：await 之后无条件写弹窗
     → 已 Esc 关掉的弹窗被响应重新弹开、旧条目覆盖新抽屉、切空间后写进别的租户。
  ② 阵营深挖 / 机会雷达：真实（20–40s）与演示（<1s）两条路互不互斥
     → 演示结果先上屏，真实响应 30s 后静默覆盖，用户可能已复制了演示提纲。
  ③ 监控轮询：一次瞬时网络错误就停摆并把按钮恢复成「运行」，而服务端还在跑；
     且 POST 返回 200 + {ok:false} 时不读，把别人发起的 shallow 进度当本次 deep 报出来。
  ④ 提及明细约 10 个筛选，命中 0 条只印「无匹配提及」，没有一键回到全部的入口。
  ⑤ 残留纯 spinner（innerText 为空）→ 看起来像「点了没反应」。
  ⑥ 真实性徽标（含 KOL 聚合徽标）没有来源说明 → 被读成知乎官方认定。

源码断言先剥 docstring/注释，避免用例被自己的说明文字喂饱（本项目已三次踩这个坑）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "webapp"
PAGES = (WEB / "pages.js").read_text(encoding="utf-8")
INTEL = (WEB / "intel.js").read_text(encoding="utf-8")
APP = (WEB / "app.js").read_text(encoding="utf-8")


def _fn(src: str, header: str) -> str:
    """按大括号配平取出函数体；行号会漂，一律按内容定位。"""
    i = src.index(header)
    j = src.index("{", i)
    depth, k = 0, j
    while k < len(src):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[j:k + 1]
        k += 1
    raise AssertionError(f"括号不配平：{header}")


# ---------------- ① 弹窗异步写回必须带代次 + 租户守卫 ----------------

def test_modal_guard_checks_generation_org_and_page():
    body = _fn(PAGES, "function modalGuard(C)")
    assert "_modalGen" in body and "orgId" in body
    # 热榜阵营深挖是在「没有弹窗」的列表页发起的：只比 _modalGen 的话，
    # 回拉期间切到别的页仍会把弹窗盖在新页上。
    assert "_gen" in body, "守卫漏了页面代次，切页后旧响应仍会弹窗"


def test_async_modal_writers_are_guarded():
    for header in ("async function openQuestion(evKey)",
                   "async function openAuthor(name)",
                   "async function diveModal(t, btn)"):
        body = _fn(PAGES, header)
        assert "modalGuard(C)" in body, f"{header} 没有取守卫基线"
        assert "if (!alive()) return;" in body, f"{header} 响应写回前没有比对守卫"
        # 守卫必须在 await 之前取、在写弹窗之前比对
        assert body.index("modalGuard(C)") < body.index("await ")
        assert body.index("if (!alive()) return;") < body.rindex("C.modal(")


def test_mention_detail_and_evidence_use_same_guard():
    body = _fn(PAGES, "async function mentionDetail(")
    assert "modalGuard(C)" in body and "if (!alive()) return;" in body
    assert "C.state._gen !== pg0" in INTEL, "intel 原文证据抽屉漏了页面代次"


def test_dive_modal_button_has_busy_state():
    body = _fn(PAGES, "async function diveModal(t, btn)")
    assert "btn.disabled = true" in body and "finally" in body
    assert "diveModal(topic, dv)" in PAGES, "调用点没把按钮传进去，busy 态形同虚设"


# ---------------- ② 真实 / 演示结果不得互相覆盖 ----------------

def test_dive_and_opportunity_runs_are_mutually_exclusive():
    for header, demo_btn in (("async function run(demo)", "demoBtn"),
                             ("async function run(d)", "demo")):
        body = _fn(PAGES, header)
        assert "runSeq" in body and "const alive = () =>" in body, f"{header} 无序号守卫"
        assert f"{demo_btn}.disabled = true" in body, f"{header} 运行期间演示按钮仍可点"
        assert "C.state._gen === pg" in body, f"{header} 守卫没覆盖切页"
        # 每一个写屏分支前都要比对
        assert body.count("if (!alive()) return;") >= 3, f"{header} 有写屏分支没守卫"


def test_run_finally_only_reenables_when_nothing_in_flight():
    """第一次 run 的 finally 不得把仍在途的第二次的闸门打开。"""
    for header in ("async function run(demo)", "async function run(d)"):
        body = _fn(PAGES, header)
        assert "if (--inFlight === 0)" in body, f"{header} finally 无条件恢复按钮"
        assert "finally { btn.disabled = false; }" not in body


# ---------------- ③ 监控轮询：瞬时错误重试 + 读 ok:false ----------------

def test_monitor_launch_reads_ok_false():
    body = _fn(PAGES, "async function launch(btn, path, label, busyLabel)")
    assert "const ack = await C.post(path);" in body, "POST 返回值被丢弃"
    assert "ack.ok === false" in body and "ack.reason" in body


def test_monitor_poll_retries_then_offers_resume():
    body = _fn(PAGES, "async function launch(btn, path, label, busyLabel)")
    assert "if (++miss < 3)" in body, "一次瞬时错误就停摆"
    assert "进度未知 · 点击续看" in body
    assert 'btn.textContent = label; C.toast("采集进度查询失败' not in body, \
        "失败后不得把按钮恢复成「运行」——服务端仍在跑，状态与事实相反"
    # 续看只重连进度，不再 POST（再 POST 只会拿到 ok:false）
    assert "btn.onclick = () => {" in body and "poll(); };" in body
    assert "btn.onclick = origClick;" in body, "任务结束后没有还原按钮 handler"


# ---------------- ④ 空态必须给回到全部的入口 ----------------

def test_mentions_empty_state_offers_reset():
    assert "清空全部筛选" in PAGES
    assert '"无匹配提及"' not in PAGES, "空态仍是一句死话"
    i = PAGES.index("清空全部筛选")
    seg = PAGES[i:i + 900]
    for ctl in ("senti.value", "risk.value", "q.value", "orgSel.value",
                "upSel.value", "ctSel.value", "srcSel.value", "offset = 0"):
        assert ctl in seg, f"清空按钮漏了筛选控件 {ctl}"


def test_hot_empty_state_still_offers_reset():
    assert "查看全部话题" in PAGES


# ---------------- ⑤ 全站不得再有裸 spinner ----------------

def test_no_bare_spinner_anywhere():
    """纯 .spinner 的 innerText 为空 —— 慢网下看起来像「点了没反应」。

    **这条闸门曾经完全失明**（V25c 审计实测）：旧正则
    `append\\((?:[^()]|\\([^()]*\\))*"spinner"\\)` 要求 "spinner" 是 append 的末位实参，
    而全站一律写 `append(E("div","spinner"), E("div","sub","…"))` ——
    "spinner" 嵌在 E() 括号组里、后面还有兄弟实参，`[^()]` 吃不下未闭合的 `(`，
    `\\([^()]*\\)` 又只吃完整闭合组，于是**对每一行都返回空**，内层断言一次都没执行。
    改为直接定位 spinner 元素本身，不再试图用正则解析嵌套调用。
    """
    total = 0
    for name, js in (("pages.js", PAGES), ("intel.js", INTEL), ("app.js", APP)):
        assert "class='spinner'" not in js and 'class="spinner"' not in js, \
            f"{name} 仍有 innerHTML 裸 spinner"
        for i, ln in enumerate(js.splitlines(), 1):
            if ln.lstrip().startswith("//"):
                continue
            for m in re.finditer(r'''["']spinner["']''', ln):
                total += 1
                # 全站 spinner 都是单行 append：同一行必须同时构造一枚 .sub 文案
                assert '"sub"' in ln or "'sub'" in ln, \
                    f"{name}:{i} spinner 旁没有文字说明：{ln.strip()[:90]}"
    # 反空转地板：判据一旦又失明，扫到的数量会掉下去，这条会红。
    # 没有这条，正则写错就退化成「零个 spinner 全部合规」的假绿。
    assert total >= 12, f"只扫到 {total} 个 spinner 上屏点（当前全站 15 个），判据可能又失明了"


# ---------------- ⑥ 真实性徽标必须带来源说明 ----------------

def test_authenticity_badges_go_through_helper():
    assert "function authBadges(m)" in PAGES and "function authTip(m)" in PAGES
    body = _fn(PAGES, "function authTip(m)")
    assert "非知乎官方标记" in body and "ad_ratio" in body
    # 旧口径（V22 之前判的）ad_ratio 为 null，不等于 0.0，必须如实说
    assert "未记录推广占比" in body
    # 无比例的条目是旧口径（模型直接给档位），对它印「代码按阈值定档」是假的机制说明
    assert "旧口径判定 · 模型直接给档位" in body
    assert "缺失不等于 0%" in body
    assert "authBadges(m).forEach" in PAGES and "authBadges(o).forEach" in PAGES
    assert "authBadges" in PAGES.split("window.RadarUI = {")[1], "helper 没导出"


def test_kol_aggregate_badge_has_provenance_tip():
    """KOL 卡是具名真人，聚合徽标比单条更需要来源说明。"""
    body = _fn(INTEL, "function kolCard(k, C, labels)")
    assert "bindTip(ab," in body
    assert "不得据此直接对具名作者采取公关/投诉/法务行动" in body


def test_intel_quote_comment_chip_reuses_helper():
    assert "commentChip" in INTEL, "intel 评论徽标仍只印知乎声明总数"
    assert 'E("span", "mention-up", "💬 " + num(cc))' not in INTEL


# ---------------- ⑦ 真实数据接入即触发的两处裸拼接 ----------------

def test_hot_opinion_upvotes_is_null_safe():
    assert '"▲ " + o.upvotes' not in PAGES, "真实观点缺赞同会印「▲ undefined」"
    assert 'o.upvotes == null ? "未返回"' in PAGES


def test_dive_modal_source_word_is_three_state():
    body = _fn(PAGES, "async function diveModal(t, btn)")
    assert 'tt.is_demo === true ? "演示智库"' in body
    assert 'tt.is_demo === false ? "官方热榜"' in body


# ---------------- ⑧ 静态资源缓存版本必须整包一致 ----------------

def test_asset_cache_version_is_uniform():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    vs = set(re.findall(r"\?v=(\d+)", html))
    assert len(vs) == 1, f"缓存版本不一致，评委会拿到新旧混合的前端：{sorted(vs)}"
    assert int(next(iter(vs))) >= 35


# ---------------- ⑨ 演示条目的标签不是大模型判定，来源必须分开说 ----------------

def test_demo_labels_are_not_claimed_as_model_output():
    """seed_corpus 直接取 e["sentiment"] / e["risk_level"] / e["authenticity"]——
    离线演示语料的标签是**语料作者写定的**，根本没经过大模型。
    对演示条目印「大模型自动判定」是假的来源标注。
    """
    seed = (ROOT / "backend/saas/seed_corpus.py").read_text(encoding="utf-8")
    assert 'sentiment=e["sentiment"]' in seed and 'authenticity=e.get("authenticity"' in seed,         "判据前提变了：演示语料标签若改由模型产生，本用例需复核"
    assert "DEMO_TAG_TIP" in PAGES and "语料作者写定，不是大模型判定" in PAGES
    assert "AGG_TIP" in PAGES
    body = _fn(PAGES, "function authTip(m)") if "function authTip(m)" in PAGES else ""
    assert body and 'm.is_demo === true' in body, "真实性徽标对演示条目仍宣称模型判定"


def test_row_level_badges_receive_the_row():
    """不传条目就只能落到聚合口径，演示条目会被误标成模型判定。"""
    for name, js in (("pages.js", PAGES), ("intel.js", INTEL)):
        for i, ln in enumerate(js.splitlines(), 1):
            for var in ("m", "o", "q"):
                for fn in ("sentiBadge", "riskBadge"):
                    pat = f"{fn}({var}."
                    if pat in ln:
                        assert f", {var})" in ln, f"{name}:{i} {fn} 没把条目传进去"
    assert "sentiBadge(c.sentiment, c)" in (WEB / "copilot.js").read_text(encoding="utf-8")


def test_standing_notes_cover_both_sources():
    for frag in ("真实采集条目由大模型判定，离线演示条目为语料预设标签",
                 "真实采集条目由大模型判定，离线演示条目为语料预设标签，两者都可能与事实不符"):
        assert frag in PAGES, f"常驻说明仍以偏概全：缺 {frag[:20]}"
    assert "以下分类为大模型自动判定" not in PAGES


# ---------------- ⑩ 哨兵值与裸小数不得上屏（移动端实拍坐实） ----------------

def test_kol_list_sentinel_none_is_not_rendered():
    """后端对「暂不入名单」的答主发 lst="none"。前端直接 map 会在
    「真实用户」徽标旁边印一个字面量 none —— 375px 实拍当场看到。
    """
    intel_src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    assert 'lst = "none"' in intel_src, "判据前提变了：哨兵值若改名，本用例需复核"
    body = _fn(INTEL, "function kolCard(k, C, labels)")
    assert 'x !== "none"' in body, "名单哨兵 none 会被当名单名渲染"


def test_kol_reason_prints_percent_not_raw_fraction():
    """round(x,3) 原样打印会在界面上出现「负面占比 0.076」。"""
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    assert "负面占比 {negratio}" not in src, "负面占比仍是裸小数"
    assert src.count("负面占比 {round(negratio * 100)}%") == 2


# ---------------- ⑪ 真实性三档色阶不得被拍平 ----------------

def test_authenticity_badge_severity_matches_intel():
    """authBadges 起初一律 r-medium，把疑似水军/反串拍平成与疑似软广同色。
    演示语料里有 103 条 suspected_troll + 145 条 sarcasm，受影响面不小。
    """
    assert 'const AUTH_CLS = { suspected_ad: "r-medium", suspected_troll: "r-high", sarcasm: "r-critical" }' in PAGES
    body = _fn(PAGES, "function authBadges(m)")
    assert "AUTH_CLS[a]" in body
    assert 'badge("r-medium", AUTH_CN[a]' not in body, "三档仍被拍平成同一色"
    # 与情报中心同一把色阶
    assert 'suspected_troll: "r-high"' in INTEL and 'sarcasm: "r-critical"' in INTEL
    # 软标必须是中性色，且不降级
    assert 'badge("s-neutral", "含推广成分")' in body


def test_soft_tag_does_not_downgrade_real_user():
    """软标是**附加**的中性标记，绝不改写 authenticity 档位。
    V24 把 else-if 拆成独立 if 后，条件不再是 a==="real_user"，
    而是「有推广标记且不是 suspected_ad」——因为 decide() 允许
    反串/水军与 has_ad_component 合法并存，那种情形也该挂软标。
    关键不变量：软标分支只 push 一枚 s-neutral 徽标，从不改档位徽标。
    """
    body = _fn(PAGES, "function authBadges(m)")
    assert 'if (m.has_ad_component && a !== "suspected_ad")' in body
    i_soft = body.index('if (m.has_ad_component')
    soft_branch = body[i_soft:]
    assert 'badge("s-neutral", "含推广成分")' in soft_branch
    assert "AUTH_CLS" not in soft_branch, "软标分支不得改写档位色阶"
    # 档位分支在前，且只认非 real_user
    assert body.index('a !== "real_user"') < i_soft


# ---------------- ⑫ 线索名单必须按证据强度排序并披露 n=1 构成 ----------------

def test_legal_watch_sorted_by_evidence_strength_not_influence():
    """按影响力排会把差评XPIN / 爱范儿 / 42号车库这类「几百篇里几篇像推广、
    平均情感还是正的」的机构媒体顶到「水军线索」第一位，第一眼就被读成对知名媒体的指控。
    """
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    # 空值不发键后，排序必须对缺键防御（.get 默认 0），否则 KeyError
    assert 'lists["legal_watch"].sort(key=lambda k: (-k.get("flagged_posts", 0), -k.get("flag_share", 0.0), -k["influence"]))' in src
    assert '"flagged_posts": flagged' in src and '"flag_share"' in src


def test_legal_watch_composition_is_disclosed_everywhere():
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    assert "legal_watch_note" in src and "样本量 n=1" in src
    assert "legal_watch_single_flag" in src
    # 导出 markdown
    assert 'd.get("legal_watch_note")' in src
    # 简报
    assert 'kd.get("legal_watch_note")' in (ROOT / "backend/saas/briefing.py").read_text(encoding="utf-8")
    # 前端
    assert "d.legal_watch_note" in INTEL
    assert "单次标记 · 低置信" in INTEL


def test_low_confidence_chip_requires_single_flag():
    body = _fn(INTEL, "function kolCard(k, C, labels)")
    assert 'lk.indexOf("legal_watch") >= 0' in body
    assert 'Number(k.flagged_posts) <= 1' in body


def test_brand_account_is_disclosed_not_asserted():
    """「影石Insta360」6/6 篇被标推广——那是品牌官方号的本职，不是水军线索。
    但接口没标 is_org_account，名字包含关系也只是猜测，所以只提示、不认定、不剔数据。
    """
    src = (ROOT / "backend/saas/intelligence.py").read_text(encoding="utf-8")
    assert "brand_tokens" in src and '"brand_name_hit"' in src
    assert "可能是品牌官方号" in src
    assert "不构成软广水军线索" in src
    body = _fn(INTEL, "function kolCard(k, C, labels)")
    assert "疑似品牌官方号" in body and "k.brand_name_hit" in body
    assert "请先人工确认账号身份" in body

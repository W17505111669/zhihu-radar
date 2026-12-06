"""V25 · 「所有按钮在桌面端与移动端都真的能用」的契约（2026-12-06 晚，逐个实测后钉死）。

用户原话：「你要测试桌面端和移动端的所有按钮，确保所有功能都能完整呈现，不能只是一个半成品」。
本轮源码清点 300 个交互元素 + 浏览器逐个实测，抓到的都不是「样式不好看」，
而是**点了没反应 / 结果凭空消失 / 失败后被困住 / 手机上根本看不到**四类半成品症状。

最值钱的四条教训：

**① 花了大模型调用的结果，切个页就没了。**
红蓝对抗一轮 7 次调用、阵营深挖与机会雷达各若干次。异步守卫丢弃过期响应是对的
（不能往卸载的容器里写），但**丢弃 ≠ 结果不存在**：红蓝已落库却只在跑完那一屏挂历史表，
深挖/机会根本不落库。修法：红蓝进页面就挂历史 + 每行可重开；深挖/机会按租户缓存最后一轮。

**② 失败路径把用户困在永久 spinner 里。**
openQuestion/openAuthor 的 catch 只 toast，而原详情已被 spinner 覆盖；
弹窗当时既没有 ✕ 也不认 Esc。必须在弹窗内给错误态 + 重试，并补齐三条关闭路径。

**③ 移动端没有 hover，所有来源声明等于不存在。**
「模型判定 / 非知乎官方标记 / 缺失不等于 0」全靠 bindTip 的 mouseenter，
手机上一条都看不到 —— 这不是样式问题，是**诚实性声明在移动端整体缺席**。

**④ 大模型输出的 markdown 星号会原样印在屏幕上。**
E() 走 textContent，不解析 markdown。登录页边界说明与副驾驶答案都中过招。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "webapp"
PAGES = (WEB / "pages.js").read_text(encoding="utf-8")
APP = (WEB / "app.js").read_text(encoding="utf-8")
INTEL = (WEB / "intel.js").read_text(encoding="utf-8")
COPILOT = (WEB / "copilot.js").read_text(encoding="utf-8")
STYLES = (WEB / "styles.css").read_text(encoding="utf-8")
HTML = (WEB / "index.html").read_text(encoding="utf-8")
ROUTERS = (ROOT / "backend/saas/routers.py").read_text(encoding="utf-8")


def _fn(src: str, sig: str) -> str:
    i = src.index(sig)
    j = src.find("\n  }", i)
    return src[i:j if j > 0 else i + 3000]


# ---------------- ① 弹窗三条关闭路径 + 失败不困人 ----------------

def test_modal_has_three_ways_out():
    assert 'id="modalX"' in HTML, "弹窗没有可见关闭钮"
    assert ".modal-x{" in STYLES
    assert 'if (e.key !== "Escape") return;' in APP, "Esc 不关弹窗"
    assert 'if (e.target.id === "modal") this.closeModal();' in APP, "点遮罩不关弹窗"
    assert 'mx.onclick = () => this.closeModal()' in APP


def test_drilldown_failure_renders_error_not_eternal_spinner():
    for name, retry in (("openQuestion(evKey)", "openQuestion(evKey)"),
                        ("openAuthor(name)", "openAuthor(name)")):
        body = _fn(PAGES, "async function " + name)
        assert "let alive = null;" in body, f"{name} 的 alive 没提到 try 外，catch 里判不了存活"
        assert "errBox(" in body, f"{name} 失败只 toast，弹窗永远停在 spinner"
        assert f"() => {retry}" in body, f"{name} 的错误态没有重试入口"


# ---------------- ② 登录/注册：await / busy 锁 / tab 闸门 / Enter ----------------

def test_login_and_register_await_afterauth():
    # 注意：'this.afterAuth(r);' 是 'await this.afterAuth(r);' 的子串，
    # 直接 not in 会永远为假。必须找**没有 await 前缀**的那些调用。
    bare = re.findall(r"(?<!await )this\.afterAuth\(", APP)
    assert not bare, f"有 {len(bare)} 处 afterAuth 未 await：reject 逃出 try/catch，错误永远空白"
    assert "await this.afterAuth(r);" in APP
    assert "await this.afterAuth({ ...r, orgs: [{ id: r.org_id }] });" in APP
    # 两处提交都要有 busy 锁与失败恢复
    assert APP.count('if (btn.disabled) return;') >= 2
    assert APP.count('btn.disabled = false; btn.textContent = t0;') >= 2


def test_entry_gate_also_locks_tabs():
    body = _fn(APP, "const gate = (on) =>")
    assert ".atab" in body, "装载途中切 tab 会重建表单、生成新闭包，两条 afterAuth 链交错写 token/orgId"
    assert "x.disabled = on" in body


def test_render_auth_owns_tab_highlight():
    body = _fn(APP, "renderAuth(tab)")
    assert 'x.classList.toggle("active", x.dataset.t === tab)' in body, \
        "高亮只由 boot 的 onclick 管，logout 后会出现「表单是登录、高亮停在注册」"


def test_both_auth_forms_submit_on_enter_with_ime_guard():
    assert APP.count('e.key === "Enter" && !e.isComposing') >= 2, \
        "注册表单没有 Enter 提交；或登录没挡中文输入法选词回车"
    assert "[name, org, email, pw].forEach(i => i.addEventListener(\"keydown\", enter));" in APP


def test_logout_clears_org_and_hash():
    body = _fn(APP, "\n  logout() {")   # 别匹配到 api() 里的 this.logout()
    assert 'localStorage.removeItem("radar_org")' in body
    assert "history.replaceState" in body, "残留 hash 会让下次登录先渲一页旧路由再被覆盖"


# ---------------- ③ 移动端：tooltip 可达 + 触控目标 ----------------

def test_tooltip_reachable_on_touch():
    body = _fn(PAGES, "function bindTip(el, linesFn)")
    assert "_coarse()" in body, "触屏没有 hover，来源声明在手机上整体缺席"
    assert 'el.addEventListener("click"' in body
    assert "e.stopPropagation(); e.preventDefault();" in body, "点徽标不该顺带打开整行详情"
    assert 'document.addEventListener("click", () => { if (_coarse()) hideTip(); });' in PAGES
    assert 'window.addEventListener("hashchange", hideTip);' in PAGES, "切页后上一页的 tooltip 会浮在新页面上"


def test_tooltip_measured_before_clamping():
    body = _fn(PAGES, "function showTip(lines, x, y)")
    assert "offsetHeight" in body, "按固定 110px 夹取会把 6 行的 authTip 推出屏幕"
    assert "Math.max(8," in body


def test_mobile_tap_targets_meet_minimum():
    blocks = [STYLES[m.start():] for m in re.finditer(r"@media\s*\(\s*max-width:\s*560px\s*\)", STYLES)]
    assert any("a.link{" in b and "min-height:36px" in b for b in blocks)
    intel = (WEB / "intel.css").read_text(encoding="utf-8")
    assert ".in-ev-tg{width:36px;height:36px" in intel, "证据展开钮 26×26 点不中"
    cop = (WEB / "copilot.css").read_text(encoding="utf-8")
    assert ".cp-close{min-height:36px" in cop


# ---------------- ④ 花钱跑出来的结果不许凭空消失 ----------------

def test_redteam_history_mounted_on_page_entry():
    body = _fn(PAGES, "Pages.redteam = {")
    assert "redteamHistory(C, host)" in body, "历史表只在跑完那一屏挂，切页回来什么都看不到"
    assert "hc.reload()" in body
    assert "renderTheater(out, r, d, C, hc)" in body, "跑完又挂一张，会出现两张同名历史卡"


def test_redteam_run_is_retrievable_from_archive():
    assert '@api.get("/pr-redteam/{run_id:int}")' in ROUTERS
    i = ROUTERS.index('@api.get("/pr-redteam/{run_id:int}")')
    body = ROUTERS[i:i + 900]
    assert "_own_run(db, org, run_id)" in body, "跨组织必须取不到"
    assert "result_json" in body
    h = _fn(PAGES, "function redteamHistory(C, host)")
    assert 'C.get("/pr-redteam/" + row.id)' in h
    assert "renderTheater(box, r" in h


def test_dive_and_opportunity_cache_before_liveness_check():
    for kind, endpoint in (("dive", "/deep-dive"), ("opp", "/opportunity-radar")):
        assert f'lastRunSave("{kind}"' in PAGES, f"{kind} 结果没缓存，切页即丢"
        # 缓存必须排在 alive 判断之前
        for m in re.finditer(re.escape(f'lastRunSave("{kind}"'), PAGES):
            tail = PAGES[m.end():m.end() + 260]
            assert "if (!alive()) return;" in tail, f"{kind} 先判存活再缓存 → 切页时仍然丢结果"
    assert 'lastRunLoad("dive"' in PAGES and 'lastRunLoad("opp"' in PAGES
    assert "restoredBar(" in PAGES and "上一轮结果" in PAGES


# ---------------- ⑤ 死按钮 / 假可点 / 文案与实现不符 ----------------

def test_donut_segments_actually_drill():
    body = _fn(PAGES, "function donut(risk, onDrill)")
    assert "onDrill(k)" in body, "标题写「点击下钻」但弧段没有 onclick"
    assert 'onDrill ? "pointer" : "help"' in body
    assert "donut(a.risk, drill)" in PAGES


def test_trend_dots_do_not_promise_a_click():
    assert 'c.style.cursor = "help"; bindTip(c,' in PAGES, "折线点只有 tooltip 却给手型，暗示可点"


def test_hot_title_is_clickable():
    assert "hot-title-link" in PAGES and ".hot-title-link{cursor:pointer}" in STYLES
    assert "titleEl.onclick = fire;" in PAGES
    assert "titleEl.onkeydown" in PAGES, "键盘不可达"


def test_hot_pagination_no_dead_more_button():
    assert "if (append && !items.length)" in PAGES, "追加 0 条仍重建「加载更多」→ 点了没反应的死循环"
    assert "↻ 重新加载榜单" in PAGES


def test_dashboard_row_click_is_caught():
    assert "if (p && p.catch) p.catch(" in PAGES, "mentionDetail 是 async，不 catch 就只剩控制台未处理拒绝"


# ---------------- ⑥ 一致性与诚实降级 ----------------

def test_copy_has_execcommand_fallback_everywhere():
    assert "async function copyPlain(txt)" in PAGES
    assert 'document.execCommand("copy")' in PAGES
    assert "navigator.clipboard.writeText(r.rewrite" not in PAGES, "复制终版声明没有兜底，受限上下文直接失败"
    assert PAGES.count("await copyPlain(") >= 2


def test_markdown_export_handles_401_like_the_rest():
    i = PAGES.index('const exp = E("button", "link", "导出 Markdown ↓")')
    body = PAGES[i:i + 1400]
    assert "res.status === 401" in body and "App.logout()" in body
    assert "exp.disabled = true" in body and "finally { exp.disabled = false;" in body


def test_upvotes_use_thousands_separator_everywhere():
    assert '"▲ " + m.upvotes' not in PAGES, "mentionEl 裸拼赞同数，与 drillRow 的千分位不一致"


def test_copilot_renders_model_bold_not_asterisks():
    assert "function appendRich(host, s)" in COPILOT
    assert 'E("strong", null, m[1])' in COPILOT
    assert COPILOT.count("appendRich(host,") >= 2
    # 仍然零 innerHTML 拼接模型文本
    assert "innerHTML" not in _fn(COPILOT, "function appendAnswer(host, text, citations)")


def test_harvest_quota_error_is_actionable_chinese():
    """实测后端原样带出上游英文：「全域检索全部失败：大疆 影石: quota exceeded」。

    中文界面上读着突兀，也没告诉用户还能用什么。归一为中文 + 出路，但不掩盖失败。
    """
    assert "function harvestErr(msg)" in PAGES
    body = _fn(PAGES, "function harvestErr(msg)")
    assert "quota" in body.lower() and "当日共享额度已用尽" in body
    assert "随包" in body and "不受影响" in body, "只说失败不给出路"
    assert "C.toast(harvestErr(s.error)" in PAGES, "采集失败 toast 没走归一"


def test_every_mention_detail_entry_is_guarded():
    """mentionDetail 是 async 且**自身没有 try/catch**：裸调用 reject 后只剩控制台
    一条未处理拒绝，用户看到的是「点了没反应」——正是本轮要消灭的那类半成品症状。

    V25 当时只给 mentionEl 一处接了 catch，另外四个入口全裸调：
    下钻行 drillRow、评论回拉重试 onRetryComments、热榜「查看全文」、intel 证据卡。
    旧契约 test_dashboard_row_click_is_caught 只断言「这种写法在文件里出现过」，
    **一个点修好了它就绿**，扫不出其余四处 —— 典型的「闸门看着在、其实只守了一个点」。
    本用例改为逐个调用点清点。
    """
    body = _fn(PAGES, "function openMention(m0, C)")
    assert "p.catch(" in body, "统一入口没接住 rejected promise"
    assert "errBox(" in body, "失败只 toast：原详情已被 spinner 覆盖，用户被困在永久「正在回拉…」"
    assert "() => openMention(m0, C)" in body, "错误态没有重试入口"
    # 基线必须在调用之后取：mentionDetail 同步段已 C.modal(spinner) 推进 _modalGen，
    # 先取基线会把自己开的 spinner 判成「已被覆盖」，错误态永远画不出来。
    assert body.index("mentionDetail(m0, C)") < body.index("modalGuard(C)"), \
        "守卫基线取在调用之前，错误态会被自己的 spinner 判死"

    allowed = ("async function mentionDetail(", "const p = mentionDetail(")
    for n, ln in enumerate(PAGES.splitlines(), 1):
        if "mentionDetail(" not in ln or any(a in ln for a in allowed):
            continue
        raise AssertionError(f"pages.js:{n} 裸调 mentionDetail，失败后用户只看到「点了没反应」：{ln.strip()[:80]}")
    assert 'pick("openMention", openMention, null)' in INTEL, \
        "intel 证据卡没走契约 C5 三级回落：对端未导出该符号时解构快照是 undefined，直接调会 TypeError 白屏"
    assert "mentionDetail(m, C); return;" not in INTEL, "intel 证据卡仍裸调 mentionDetail"
    assert "openMention" in INTEL.split("\n")[3], "intel 没从 RadarUI 取 openMention"
    assert "openMention" in PAGES.split("window.RadarUI = {")[1][:400], "统一入口没导出，intel 取不到"
def test_demo_space_monitors_are_snapshot_inactive(c):
    """演示空间的随包语料同样是**历史快照**，监控必须与真实语料路径同口径 inactive。

    V25 帧审计坐实：seed_space 建 Monitor 时漏传 is_active，落到 models 的 default=True，
    前端把「从未运行」的快照渲染成绿色「调度中 · 每 60 分钟自动运行」——
    与 real_corpus.py 已修好的那条路径相反，也与 pages.js 自己的注释相反。
    旧闸门 test_real_monitors_are_snapshot_inactive 只守真实入口，演示入口整条漏网。
    """
    r = c.post("/api/v1/auth/demo-login?sandbox=d00d00d00d01")
    assert r.status_code == 200, r.text
    j = r.json()
    H = {"Authorization": f"Bearer {j['token']}", "X-Org-Id": str(j["org_id"])}
    mons = c.get("/api/v1/monitors", headers=H).json()
    rows = mons if isinstance(mons, list) else mons.get("items", [])
    assert len(rows) >= 1, "演示组织必须至少有随包监控，否则本用例是空转"
    assert all(m.get("is_active") is False for m in rows),         "演示快照监控被建成 active：前端会显示「调度中」，与同格「从未运行」自相矛盾"


def test_health_board_title_says_space_not_brand():
    """健康度榜里混有非品牌空间，标题不许说「品牌」。

    帧审计坐实：榜内有「热榜广场」（brand=全网热榜、competitors 为空），
    标题却写「9 大品牌」。数字与旁白都没错，错的是同一张卡上混用两种口径。
    先断言「确实存在非品牌空间」，否则这条闸门前提出题、恒真空转。
    """
    from backend.saas import seed_corpus as SC
    assert [s for s in SC.SPACES if not s["competitors"]],         "前提不成立：若全部空间都是品牌，本用例就没有意义"
    body = _fn(PAGES, "function ovBoard(d, C)")
    assert "大产业空间口碑健康度横向对比榜" in body, "榜标题没改成产业空间口径"
    assert "大品牌" not in body, "榜标题仍把非品牌空间算作品牌"
    # 同一个函数里还有展开按钮。第一版只查「大品牌」，按钮写的是「个品牌」——
    # 没有「大」字，闸门照不到，修了标题按钮还漏着。对抗审计坐实为假闸门。
    assert "ov-toggle" in body, "前提不成立：展开按钮不在 ovBoard 里，本条守不住它"
    assert "个产业空间" in body and "个品牌" not in body,         "展开按钮仍把非品牌空间算作品牌"
    # 页头副标题对每个空间都渲染，包括没有品牌标的的热榜广场
    assert "本空间舆情总览" in PAGES and '"品牌舆情总览"' not in PAGES,         "作战总览副标题对非品牌空间仍写「品牌舆情总览」"


def test_event_status_labels_are_same_across_app_and_export():
    """同一个 monitoring 键，App 情报中心与导出战报必须印同一个词。

    审计坐实：briefing._STATUS 写「监测中」，intelligence._EVENT_STATUSES 与
    intel.js STATUS_LABEL 写「待处置」。随包语料是历史快照、聚类事件从无人工流转，
    status 一律回落 monitoring，于是导出的 HTML 战报页眉写「历史快照」、
    正文每行却挂「监测中」——同一份文档自相矛盾。这是 is_active 之外
    另一个表达「活跃」的字段，两条 is_active 修复完全覆盖不到它。
    """
    from backend.saas import briefing as B, intelligence as I
    assert B._STATUS == I._EVENT_STATUSES,         f"导出战报与情报中心状态文案不同源：{B._STATUS} vs {I._EVENT_STATUSES}"
    intel = (ROOT / "webapp/intel.js").read_text(encoding="utf-8")
    for k, v in I._EVENT_STATUSES.items():
        assert f'{k}: "{v}"' in intel, f"intel.js 的 {k} 标签与后端不一致"
    # 兜底徽标（无人工流转记录时走这条）也必须同源，不能只在字典里改
    assert f'st-monitoring">{I._EVENT_STATUSES["monitoring"]}<' in         (ROOT / "backend/saas/briefing.py").read_text(encoding="utf-8"),         "兜底徽标文案没跟着字典改"
def test_last_run_bar_formats_local_time_not_utc_slice():
    """「上一轮结果」必须按本地时区显示，不能直接切 toISOString() 的串。

    帧审计坐实：写入端存的是 toISOString()（UTC），显示端 slice(5,16) 直接切，
    本地 12-07 00:26 被印成「12-06 16:26」——把三分钟前的实时结果标成昨天下午的旧结果，
    与同一行「本次会话内缓存」自相矛盾。dive 与 opp 共用 restoredBar，一处错两镜错。
    """
    body = _fn(PAGES, "function restoredBar(at, onClear)")
    assert "new Date(at)" in body, "没有把时间串解析成 Date，仍在切字符串"
    assert "getHours()" in body and "getMonth()" in body, "没用本地时区取字段"
    assert ".slice(5, 16)" not in body, "仍在直接切 ISO 串（那是 UTC）"


def test_spike_alert_label_distinguishes_snapshot_volume_from_real_hotlist():
    """kind=spike 被两条语义不同的路径共用，标签必须按来源分派。

    services 的真 hot_list 命中与 seed_corpus 对历史快照做的声量统计都写 kind="spike"。
    一律印「热榜破圈」等于谎称一条 2020 年的快照回答此刻上了知乎热榜——
    与 monitors 页刚修过的「快照渲染成实时」是同一类错，在告警页的残留。
    """
    assert '[声量爆发' in PAGES, "没有按正文前缀识别快照声量统计"
    assert "声量爆发 · 历史快照" in PAGES, "快照声量统计没有自己的标签"
    assert "🔥 热榜破圈" in PAGES, "真热榜命中的标签被误删"
    # 反空转：分派必须发生在渲染 spike 的那一行，而不是文件里随便某处出现这些字
    line = next((l for l in PAGES.splitlines()
                 if 'a.kind === "spike"' in l and "mention-author" in l), None)
    assert line, "没定位到告警标签渲染行"
    assert "spikeLabel" in line, "渲染行仍在用固定字符串，分派没接上"

/* 舆情雷达 SaaS · 品牌情报副驾驶。右侧常驻抽屉，全库溯源问答，每句结论角标可点开原帖。
   零外部依赖 / 零构建：复用 window.RadarUI 原生组件；mount 幂等，仅更新租户上下文。 */
(function () {
  "use strict";

  // ---------- 原生 DOM 助手（与 RadarUI.E 同构，保证本模块自足） ----------
  const E = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; };
  const UI = () => window.RadarUI || {};
  const SENTI = { positive: "正面", negative: "负面", neutral: "中性" };
  function sentiBadge(s, m) { const u = UI(); return u.sentiBadge ? u.sentiBadge(s, m) : E("span", "badge s-" + s, SENTI[s] || s); }
  // 角标 / 迷你卡点击 → 弹原回答详情（优先复用 RadarUI，缺失时兜底）
  // 契约 C5：mentionDetail 已改 async（内部自己按需回拉全文），忽略返回值即可兼容。
  // 但 async 之后失败会变成 rejected promise，不接就只是控制台一条未处理拒绝、用户毫无反馈，所以必须 catch。
  // 这里**不额外回拉**：/copilot/ask 的 citations 后端不瘦身（离线响应仅 22–30 KB），本来就带全文与评论楼。
  function openDetail(c) {
    const u = UI();
    const fail = e => { if (ctx && ctx.toast) ctx.toast((e && e.message) || "原帖详情加载失败", "err"); };
    if (u.mentionDetail) {
      try {
        const r = u.mentionDetail(c, ctx);
        if (r && typeof r.catch === "function") r.catch(fail);
      } catch (e) { fail(e); }
      return;
    }
    const w = E("div"); w.append(E("h3", null, "原帖详情"));
    // 共享长文渲染器（问题栏/答主卡/分段正文/评论楼）；缺失时退回纯文本，绝不白屏
    w.append(u.renderPost ? u.renderPost(c) : E("div", "mention-text", c.content || ""));
    if (ctx && ctx.modal) ctx.modal(w);
  }

  // ---------- 高管高频一键追问 ----------
  const CHIP_TEXTS = [
    "总结最致命的 3 个产品缺陷并附原帖",
    "对比竞品我们输在哪些维度",
    "列出最需优先沟通的 3 位知乎大 V",
    "给售后总监出一份投诉问责清单",
  ];

  // ---------- 模块状态 ----------
  let ctx = null, built = false, prevOverflow = "";
  let root, fab, mask, drawer, scroll, msgList, ta, sendBtn;
  const chipEls = [];
  const state = { open: false, sending: false, orgId: undefined, messages: [] };

  const isNarrow = () => !!(window.matchMedia && window.matchMedia("(max-width:900px)").matches);
  const histKey = () => "copilot_hist_" + (state.orgId || "anon");
  function persist() { try { sessionStorage.setItem(histKey(), JSON.stringify(state.messages.slice(-20))); } catch (e) {} }
  function restore() { try { const s = sessionStorage.getItem(histKey()); if (s) { const a = JSON.parse(s); if (Array.isArray(a)) return a; } } catch (e) {} return []; }

  // ---------- 渲染：答案文本（DOM 逐段构建，绝不 innerHTML 拼接模型文本） ----------
  // 大模型爱用 **加粗** 标记小标题。E()/textContent 不解析 markdown，
  // 直接 append 文本会把星号原样印在答案里（实测一次回答里 6 对）。
  // 这里只认 **…** 这一种强调，逐段建 <strong>，其余一律走 textNode —— 仍然零 innerHTML。
  function appendRich(host, s) {
    const bold = /\*\*([^*\n]+)\*\*/g;
    let last = 0, m;
    while ((m = bold.exec(s)) !== null) {
      if (m.index > last) host.append(document.createTextNode(s.slice(last, m.index)));
      host.append(E("strong", null, m[1]));
      last = m.index + m[0].length;
    }
    if (last < s.length) host.append(document.createTextNode(s.slice(last)));
  }

  function appendAnswer(host, text, citations) {
    const byId = {};
    (citations || []).forEach(c => { if (c && c.id != null) byId[c.id] = c; });
    const re = /\[#M(\d+)\]/g;
    let last = 0, m;
    while ((m = re.exec(text)) !== null) {
      if (m.index > last) appendRich(host, text.slice(last, m.index));
      const id = parseInt(m[1], 10);
      const cite = byId[id];
      const chip = E("span", "cp-cite" + (cite ? "" : " cp-cite-miss"), "#M" + id);
      if (cite) { chip.title = "查看 " + (cite.author ? "@" + cite.author : "作者未返回") + " 的原帖"; chip.onclick = () => openDetail(cite); }
      else chip.title = "该角标无法溯源";
      host.append(chip);
      last = m.index + m[0].length;
    }
    if (last < text.length) appendRich(host, text.slice(last));
  }

  function citeCard(c) {
    const card = E("div", "cp-cite-card");
    const h = E("div", "cp-cite-h");
    // V14 溯源三态：后端 copilot._citation 走 intelligence.post_meta，已带 is_demo。
    // 缺键时不渲染，绝不把未知说成「真实采集」。
    const sbFn = UI().srcBadge;
    const sb = typeof sbFn === "function" ? sbFn(c) : null;
    if (sb) h.append(sb);
    h.append(E("span", "cp-cite-tag", "#M" + c.id));
    h.append(E("span", "cp-cite-author", "@" + (c.author || "未返回")));
    if (c.upvotes != null) h.append(E("span", "cp-cite-up", "▲ " + c.upvotes));
    h.append(sentiBadge(c.sentiment, c));
    // V24：引证卡从前零真实性标注，一条疑似软广只挂绿标「真实采集」，比不标更易误读。
    const ab = UI().authBadges;
    if (typeof ab === "function") ab(c).forEach(b => h.append(b));
    card.append(h);
    if (c.title) card.append(E("div", "cp-cite-title", c.title));
    card.onclick = () => openDetail(c);
    return card;
  }

  // 统计行：数字全部来自 API（真实 DB 聚合），缺失即如实省略
  function buildStats(s, hits) {
    if (!s) return "";
    const parts = [];
    if (s.total != null) parts.push("全库 " + s.total + " 条");
    if (hits != null) parts.push("取证 " + hits + " 条");
    const p1 = v => (Math.round(v * 1000) / 10) + "%";   // 0.1pp 无损，不二次进位
    if (s.negative_ratio != null) parts.push("声量负面 " + p1(s.negative_ratio));
    if (s.weighted_negative_ratio != null) parts.push("加权负面 " + p1(s.weighted_negative_ratio));
    return parts.length ? "📊 " + parts.join(" · ") : "";
  }

  function renderUser(msg) { const w = E("div", "cp-msg cp-user"); w.append(E("div", "cp-bubble-user", msg.text)); return w; }

  function renderBot(msg) {
    const r = msg.data || {};
    const wrap = E("div", "cp-msg cp-bot");
    const card = E("div", "cp-card");
    const meta = E("div", "cp-meta-top");
    if (r.mode === "llm") meta.append(E("span", "cp-mode cp-mode-llm", "大模型 · 全库溯源"));
    else if (r.mode === "retrieval") meta.append(E("span", "cp-mode cp-mode-retrieval", "离线检索汇总引擎"));
    if (r.elapsed_ms != null) meta.append(E("span", "cp-elapsed", "用时 " + r.elapsed_ms + "ms"));
    if (meta.childNodes.length) card.append(meta);

    const ans = E("div", "cp-answer");
    appendAnswer(ans, r.answer == null ? "" : String(r.answer), r.citations || []);
    card.append(ans);

    if (r.stripped_citations && r.stripped_citations > 0)
      card.append(E("div", "cp-stripped", "已剔除 " + r.stripped_citations + " 个无法溯源的角标"));

    const statsLine = buildStats(r.stats, r.hits);
    if (statsLine) card.append(E("div", "cp-stats", statsLine));

    const cits = r.citations || [];
    if (cits.length) {
      const sec = E("div", "cp-cites");
      sec.append(E("div", "cp-cites-h", "📎 引用 " + cits.length + " 条原帖"));
      cits.forEach(c => sec.append(citeCard(c)));
      card.append(sec);
    }
    wrap.append(card);
    return wrap;
  }

  function renderThinking() {
    const w = E("div", "cp-msg cp-bot");
    const b = E("div", "cp-thinking");
    const dots = E("span", "cp-dots"); dots.append(E("i"), E("i"), E("i"));
    b.append(dots, E("span", null, "思考中…"));
    w.append(b);
    return w;
  }

  function renderError(message, question) {
    const w = E("div", "cp-msg cp-bot");
    const card = E("div", "cp-card cp-err-card");
    card.append(E("div", "cp-err-title", "⚠ 请求失败"));
    card.append(E("div", "cp-err-msg", message));
    const btn = E("button", "cp-retry", "重试"); btn.type = "button";
    btn.onclick = () => { w.remove(); ask(question); };
    card.append(btn); w.append(card);
    return w;
  }

  function renderSystem(text) { return E("div", "cp-system", text); }

  function renderWelcome() {
    const w = E("div", "cp-msg cp-bot");
    const card = E("div", "cp-card");
    card.append(E("div", "cp-welcome-h", "🧠 品牌情报副驾驶"));
    card.append(E("div", "cp-welcome", "我会检索本空间全部知乎长文讨论，每个结论都附可点开的原帖角标（如 [#M12]）。点上方高管追问，或直接输入你的问题。"));
    w.append(card);
    return w;
  }

  function rebuild() {
    msgList.innerHTML = "";
    if (!state.messages.length) msgList.append(renderWelcome());
    else state.messages.forEach(m => msgList.append(m.role === "user" ? renderUser(m) : renderBot(m)));
    scrollToBottom();
  }

  function scrollToBottom() { if (scroll) requestAnimationFrame(() => { scroll.scrollTop = scroll.scrollHeight; }); }
  function autoGrow() { if (!ta) return; ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, 120) + "px"; }
  function setSending(on) {
    if (root) root.classList.toggle("cp-sending", on);
    if (ta) ta.disabled = on;
    if (sendBtn) sendBtn.disabled = on;
    chipEls.forEach(c => { c.disabled = on; });
  }

  // ---------- 问答核心 ----------
  async function ask(question) {
    if (state.sending || !ctx) return;
    state.sending = true; setSending(true);
    const oid = state.orgId;                       // 记录发起时的租户，跨租户结果丢弃
    const thinking = renderThinking(); msgList.append(thinking); scrollToBottom();
    try {
      const r = await ctx.post("/copilot/ask", { question: question });
      thinking.remove();
      if (state.orgId !== oid) return;             // 期间切了空间 → 不污染新对话
      const msg = { role: "bot", data: r, q: question };
      state.messages.push(msg); persist();
      msgList.append(renderBot(msg));
    } catch (e) {
      thinking.remove();
      if (state.orgId === oid) msgList.append(renderError((e && e.message) || "请求失败", question));
    } finally {
      state.sending = false; setSending(false); scrollToBottom();
      if (state.open && ta) ta.focus();
    }
  }

  function send(text) {
    const q = String(text == null ? "" : text).trim();
    if (!q || state.sending) return;
    const msg = { role: "user", text: q };
    state.messages.push(msg); persist();
    msgList.append(renderUser(msg));
    if (ta) { ta.value = ""; autoGrow(); }
    scrollToBottom();
    ask(q);
  }

  function clearChat() {
    if (state.sending) return;
    state.messages = []; persist(); rebuild();
    if (ctx && ctx.toast) ctx.toast("对话已清空");
  }

  // ---------- 开合 ----------
  function open() {
    if (!built) return;
    state.open = true; root.classList.add("cp-open");
    if (isNarrow()) { prevOverflow = document.body.style.overflow; document.body.style.overflow = "hidden"; }
    scrollToBottom();
    setTimeout(() => { if (ta && !ta.disabled) ta.focus(); }, 60);
  }
  function close() {
    state.open = false;
    if (root) root.classList.remove("cp-open");
    if (isNarrow()) document.body.style.overflow = prevOverflow || "";
  }
  function toggle() { state.open ? close() : open(); }

  function onKey(e) {
    if (e.isComposing || e.keyCode === 229) return;   // 中文输入法回车不发送
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(ta.value); }
  }
  function onEsc(e) {
    if (e.key !== "Escape") return;
    const mo = document.getElementById("modal");      // 原帖详情 modal 优先关闭，抽屉保留
    if (mo && !mo.classList.contains("hidden")) { if (ctx && ctx.closeModal) ctx.closeModal(); return; }
    if (state.open) close();
  }

  // ---------- 构建 DOM（仅一次） ----------
  function build() {
    root = E("div", "cp-root");

    fab = E("button", "cp-fab"); fab.type = "button"; fab.title = "品牌情报副驾驶";
    fab.append(E("span", "cp-fab-ico", "🧠"), E("span", "cp-fab-label", "情报副驾驶"));
    fab.onclick = toggle;

    mask = E("div", "cp-mask"); mask.onclick = close;

    drawer = E("aside", "cp-drawer");
    const head = E("div", "cp-head");
    const hm = E("div", "cp-head-main");
    hm.append(E("div", "cp-title", "🧠 品牌情报副驾驶"), E("div", "cp-sub", "全库溯源 · 每句结论可点开原帖"));
    const ha = E("div", "cp-head-actions");
    const clearBtn = E("button", "cp-icon-btn", "🗑 清空"); clearBtn.type = "button"; clearBtn.onclick = clearChat;
    const closeBtn = E("button", "cp-icon-btn cp-close", "✕"); closeBtn.type = "button"; closeBtn.title = "关闭"; closeBtn.onclick = close;
    ha.append(clearBtn, closeBtn); head.append(hm, ha);

    scroll = E("div", "cp-scroll");
    const chips = E("div", "cp-chips");
    CHIP_TEXTS.forEach(t => { const c = E("button", "cp-chip", t); c.type = "button"; c.onclick = () => send(t); chips.append(c); chipEls.push(c); });
    msgList = E("div", "cp-msgs");
    scroll.append(chips, msgList);

    const input = E("div", "cp-input");
    ta = E("textarea", "cp-ta"); ta.rows = 1; ta.placeholder = "问点什么…（Enter 发送 / Shift+Enter 换行）";
    ta.addEventListener("input", autoGrow);
    ta.addEventListener("keydown", onKey);
    sendBtn = E("button", "cp-send", "发送"); sendBtn.type = "button"; sendBtn.onclick = () => send(ta.value);
    input.append(ta, sendBtn);

    drawer.append(head, scroll, input);
    root.append(fab, mask, drawer);
    document.body.append(root);
    document.addEventListener("keydown", onEsc);
  }

  // ---------- 挂载（幂等：重复调用只更新 ctx / 租户上下文） ----------
  function mount(C) {
    ctx = C;
    if (!built) { build(); built = true; }
    const oid = C && C.state && C.state.orgId != null ? String(C.state.orgId) : null;
    if (state.orgId !== oid) {
      const hadPrev = state.orgId !== undefined;
      state.orgId = oid;
      if (hadPrev) {
        // 切换空间：只重建视图、恢复目标空间自己的历史，绝不落盘
        // （旧实现在此 persist() 会把空数组写进目标空间的 histKey，抹掉它已存的历史）
        state.messages = restore(); rebuild();
        if (oid != null) msgList.append(renderSystem(state.messages.length
          ? "已切换空间 · 已恢复该空间的历史对话"
          : "已切换空间 · 该空间暂无历史对话"));
      } else {
        // 首次挂载：恢复本空间历史（跨刷新持久化）
        state.messages = restore(); rebuild();
      }
    }
  }

  window.Copilot = { mount: mount, open: open, close: close, toggle: toggle };
})();